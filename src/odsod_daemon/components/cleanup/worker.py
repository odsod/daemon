"""Independent dictation and ambient cleanup lanes.

Only dictation goes through the LLM. Ambient text gets the code filters, and
the vault agent cleans the interactions it keeps (ADR-0012)."""

import asyncio

from odsod_daemon.components.cleanup import filters, guard, prompt
from odsod_daemon.components.cleanup.contract import TextRecord
from odsod_daemon.components.cleanup.language import code
from odsod_daemon.components.segmentation.config import Speech
from odsod_daemon.components.transcription.host import (
    Host,
    HostUnavailable,
    InputFailed,
    fingerprint,
)
from odsod_daemon.components.transcription.queue import Backlog, Inbox
from odsod_daemon.lib import clock, config, glossary, inference, paths, power, streams


def ambient(record: dict, speech: Speech) -> TextRecord:
    """Filter one ambient line. The words stay as whisper wrote them."""
    text = filters.unwrap(filters.loops(record.get("text") or ""))
    result = TextRecord(
        ts=clock.iso(),
        input=record["input"],
        outcome=record["outcome"],
        text="",
        channel=record["channel"],
        start=record["start"],
        end=record["end"],
        language=code(record.get("language")),
        ms=0,
        setup=fingerprint({"model": None, "speech": speech.model_dump()}),
    )
    if result.outcome != "ok":
        return result
    if (
        not filters.fillers(text)
        or filters.phantom(text, speech.phantoms)
        or filters.glossary_echo(text, glossary.terms(glossary.current()))
    ):
        result.outcome = "empty"
        return result
    result.text = text
    return result


async def dictation(
    record: dict,
    speech: Speech,
    host: Host,
    *,
    once: bool,
    client: inference.LlamaClient | None = None,
) -> TextRecord:
    common = config.load_common()
    entries = glossary.current()
    terms = glossary.terms(entries)
    system, digest = prompt.render(speech, terms)
    heard = record.get("text") or ""
    # Before the LLM: a reply without the loop would fail the length guard.
    source = filters.loops(filters.fillers(heard))
    result = TextRecord(
        ts=clock.iso(),
        input=record["input"],
        outcome=record["outcome"],
        text="",
        channel=record["channel"],
        start=record["start"],
        end=record["end"],
        language=code(record.get("language")),
        ms=0,
        prompt=digest,
        setup=fingerprint(
            {
                "url": common.inference.llama_url,
                "model": "default",
                "prompt": digest,
                "temperature": 0,
                "enable_thinking": False,
                "language_pin": True,
                "speech": speech.model_dump(),
            }
        ),
    )
    if result.outcome != "ok":
        return result
    if (
        not source
        or filters.phantom(source, speech.phantoms)
        or filters.glossary_echo(source, terms)
    ):
        result.outcome = "empty"
        return result

    async def wait_for_power() -> None:
        began = clock.monotonic()
        while (
            inference.is_loopback(common.inference.llama_url) and not power.on_mains()
        ):
            if once and clock.monotonic() - began >= 60:
                raise HostUnavailable("on battery; work remains pending")
            await clock.sleep(2)

    await wait_for_power()
    began = clock.monotonic()
    timeout_s = speech.dictation.cleanup_timeout_ms / 1000
    owned = client is None
    client = client or inference.LlamaClient(common.inference.llama_url, timeout_s=180)

    async def request():
        return await client.complete(
            prompt.messages(
                system,
                source,
                result.language or "und",
                glossary.hints(glossary.relevant(entries, source)),
            ),
            max_tokens=max(64, 2 * len(source) // 3),
            temperature=0,
        )

    try:
        async with clock.timeout(timeout_s):
            reply, _ = await host.call(
                request,
                attempts=speech.attempts,
                once=once,
                raw_on_host=True,
                before_request=wait_for_power,
            )
        reply = guard.clean(reply)
        if not reply:
            result.raw, result.raw_reason, result.text = True, "llm-empty", source
        else:
            why = guard.reason(source, reply)
            if why:
                result.raw, result.raw_reason, result.text = True, why, source
            else:
                result.text = reply
    except TimeoutError, HostUnavailable:
        result.raw, result.raw_reason, result.text = True, "timeout", source
    except InputFailed as error:
        result.outcome, result.error = "failed", str(error)
    finally:
        if owned:
            await client.aclose()
    if result.text and result.text != heard:
        result.heard = heard
    result.ts = clock.iso()
    result.ms = round((clock.monotonic() - began) * 1000)
    return result


async def lane(speech: Speech, dictated: bool, *, once: bool) -> None:
    state = paths.roots().state
    source = state / "asr" / speech.backend
    destination = state / "text"
    host = Host("llama")
    common = config.load_common()
    backlog = Backlog(
        [source],
        destination,
        days=common.retention_days,
        field="input",
        keep=lambda r: (r["channel"] == "dic") == dictated,
    )
    async with (
        inference.LlamaClient(common.inference.llama_url) as client,
        Inbox([source]) as inbox,
    ):
        while True:
            inbox.prepare()
            todo = backlog.read(clock.utc_now())
            if not todo:
                if once:
                    return
                await inbox.wait()
                continue
            result = (
                await dictation(todo[0], speech, host, once=once, client=client)
                if dictated
                else ambient(todo[0], speech)
            )
            streams.append(
                streams.day_path(destination, clock.utc_now().date()),
                result.model_dump(mode="json"),
            )


async def run(speech: Speech, *, once: bool = False) -> None:
    # ADR-0024: a satellite handles only its dictation; the base does ambient.
    satellite = config.load_common().role == "satellite"
    async with asyncio.TaskGroup() as group:
        for dictated in (True,) if satellite else (True, False):
            group.create_task(lane(speech, dictated, once=once))
