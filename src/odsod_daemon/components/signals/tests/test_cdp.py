import asyncio
import json
import ssl

from odsod_daemon.components.signals import cdp


async def json_server(body: bytes):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_tab_list_reads_no_ca_file(monkeypatch):
    """Live laptop 2026-11-24: a reinstall removed the CA file under the
    running pipeline, and the next tab poll crashed it. Plain HTTP on
    127.0.0.1 needs no certificates."""
    body = json.dumps(
        [{"title": "t", "url": "u", "type": "page", "webSocketDebuggerUrl": "w"}]
    ).encode()
    server, port = await json_server(body)

    def gone(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(ssl, "create_default_context", gone)
    try:
        tabs = await cdp.list_tabs(port)
    finally:
        server.close()
        await server.wait_closed()
    assert [t.title for t in tabs] == ["t"]


async def test_tab_titles_come_back_unescaped():
    """Chromium HTML-escapes `/json/list` titles, but ADR-0029 writes the
    plain title to the meeting record and the interaction document."""
    titles = [
        "Meet \u2013 Bi-weekly BIZ &amp; BUILD session",
        "Meet \u2013 Renoa&lt;&gt;Way",
    ]
    body = json.dumps(
        [
            {"title": title, "url": "u", "type": "page", "webSocketDebuggerUrl": "w"}
            for title in titles
        ]
    ).encode()
    server, port = await json_server(body)
    try:
        tabs = await cdp.list_tabs(port)
    finally:
        server.close()
        await server.wait_closed()
    assert [t.title for t in tabs] == [
        "Meet \u2013 Bi-weekly BIZ & BUILD session",
        "Meet \u2013 Renoa<>Way",
    ]
