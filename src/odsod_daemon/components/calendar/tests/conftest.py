"""A fake iCal feed server: files on 127.0.0.1, a status or a redirect."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

TESTDATA = Path(__file__).parent / "testdata"


class FakeFeed:
    """Serve iCal files on 127.0.0.1; a status or a redirect fails the fetch."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {
            "secret.ics": (TESTDATA / "weekly.ics").read_bytes()
        }
        self.statuses: dict[str, int] = {}
        self.redirects: dict[str, str] = {}
        self.gets = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                outer.gets += 1
                name = urlsplit(self.path).path.lstrip("/")
                target = outer.redirects.get(name)
                if target is not None:
                    self.send_response(302)
                    self.send_header("location", target)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                data = outer.files.get(name)
                status = outer.statuses.get(name, 200 if data is not None else 404)
                self.send_response(status)
                self.send_header("content-length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, name: str = "secret.ics") -> str:
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/{name}?token=x"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def fake_feed() -> Iterator[FakeFeed]:
    server = FakeFeed()
    try:
        yield server
    finally:
        server.close()
