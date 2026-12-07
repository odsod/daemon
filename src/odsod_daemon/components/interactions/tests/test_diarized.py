"""Diarized documents: front matter, comments, participants and pass order."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from odsod_daemon.components.diarization.contract import ClusterInfo, Segment
from odsod_daemon.components.interactions import batch, diarize, service
from odsod_daemon.components.interactions.batch import process, records
from odsod_daemon.components.interactions.boundaries import Boundary, detect
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.contract import parse_front_matter
from odsod_daemon.components.interactions.render import metadata, render
from odsod_daemon.components.interactions.speakers import Voices, name
from odsod_daemon.lib import clock, healthfile, paths

NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)
C = InteractionsConfig()


def stamp(seconds=0):
    return clock.iso(NOW + timedelta(seconds=seconds))


def utterance(seconds=0, channel="sys"):
    return dict(
        ts=stamp(seconds),
        kind="utterance",
        id=f"{channel}-{seconds}",
        start=stamp(seconds),
        end=stamp(seconds + 10),
        channel=channel,
    )


def event(kind, seconds=0, **extra):
    return dict(ts=stamp(seconds), at=stamp(seconds), kind=kind, **extra)


def boundary(utterances=None, events=None):
    coverage = [dict(channel=c, end=stamp(1000)) for c in ("mic", "sys")]
    return detect(utterances or [utterance()], events or [], coverage, [], NOW, C)[0]


def cluster_voices(*labels):
    return Voices(
        clusters={
            f"c{index}": ClusterInfo(
                label=label, name=label, score=0.75, source="vault", duration_s=10
            )
            for index, label in enumerate(labels)
        },
        segments=[
            Segment(cluster=f"c{index}", start_s=index * 10, end_s=index * 10 + 10)
            for index in range(len(labels))
        ],
    )


def text_of(line, text="Hej"):
    return dict(line, input=line["id"], outcome="ok", text=text)


def named(b, voices, events=(), text="Hej"):
    """One sys line of the boundary, named with the clusters."""
    line = text_of(utterance(), text)
    line["at"] = line["start"]
    return name([line], b.start, b.meeting, list(events), C, voices=voices)


def test_front_matter_holds_the_cluster_with_its_label_name_score_and_source():
    b = boundary()
    voices = cluster_voices("Alice")
    lines = named(b, voices)

    meta = metadata(b, lines, [], "host", UTC, voices=voices)

    assert meta.diarization is not None
    cluster = meta.diarization["c0"]
    assert (cluster.label, cluster.name, cluster.score, cluster.source) == (
        "Alice",
        "Alice",
        0.75,
        "vault",
    )
    text = render(meta, "Sync", lines, UTC)
    assert "diarization:" in text
    assert parse_front_matter(text).diarization == meta.diarization


def test_no_diarization_block_without_clusters():
    b = boundary()
    meta = metadata(b, [], [], "host", UTC)
    assert meta.diarization is None
    text = render(meta, "Sync", [], UTC)
    assert "diarization" not in text
    assert parse_front_matter(text).diarization is None


def test_a_line_comment_carries_its_cluster():
    b = boundary()
    voices = cluster_voices("Alice")
    lines = named(b, voices)

    text = render(metadata(b, lines, [], "host", UTC, voices=voices), "T", lines, UTC)

    assert "<!-- id:sys-0 spk:c0 -->" in text


@pytest.mark.parametrize(
    "name_of_line,expected",
    [
        ("Alice", ["Alice"]),
        ("Speaker 1", []),
        ("Speaker 12", []),
        ("Room", []),
        ("Others", []),
        ("Owner", []),
    ],
)
def test_participants_leave_out_the_placeholder_labels(name_of_line, expected):
    b = boundary()
    line = text_of(utterance())
    line.update(name=name_of_line, at=stamp())
    meta = metadata(b, [line], [], "host", UTC)
    assert meta.participants == expected


def test_process_names_a_recorder_mic_line_with_its_cluster(temp_root):
    (temp_root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "inference": {
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                        "whisper_url": "http://localhost:8178",
                    }
                }
            }
        )
    )
    (temp_root / "state/events/recorder").mkdir(parents=True)
    roots = paths.Roots(
        state=temp_root / "state", run=temp_root / "run", config=temp_root / "config"
    )
    mic = [utterance(channel="mic", seconds=index * 10) for index in range(4)]
    b = boundary(mic)
    cluster = Voices(
        clusters={"c0": ClusterInfo(label="Alice", name="Alice", duration_s=40)},
        segments=[Segment(cluster="c0", start_s=0, end_s=40)],
    )

    process(
        b, [text_of(line) for line in mic], [], C, roots, "test", UTC, voices=cluster
    )

    document = next(
        (temp_root / "state/documents/interactions").glob("*.md")
    ).read_text()
    assert "**Alice:** Hej" in document
    assert "spk:c0" in document


# --- the pass waits for the diarization record (ADR-0016 step 5 before 7) ---


@pytest.fixture
def worker(temp_root):
    (temp_root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "inference": {
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                        "whisper_url": "http://localhost:8178",
                    }
                }
            }
        )
    )
    worker = service.Worker(InteractionsConfig(), paths.roots())
    worker.diarize = diarize.Settings(enabled=True)
    start = clock.utc_now() - timedelta(hours=1)
    for index in range(4):
        at = start + timedelta(seconds=index * 10)
        line = dict(
            ts=clock.iso(at),
            kind="utterance",
            id=f"line-{index}",
            channel="sys",
            start=clock.iso(at),
            end=clock.iso(at + timedelta(seconds=10)),
        )
        worker.view.insert("utterances/ambient", line)
        worker.view.insert(
            "text", dict(line, kind="text", input=line["id"], outcome="ok", text="Hej")
        )
    for channel in ("mic", "sys"):
        worker.view.insert(
            "coverage",
            dict(ts=clock.iso(), kind="covered", channel=channel, end=clock.iso()),
        )
    return worker


def documents(worker):
    return list((worker.roots.state / "documents/interactions").glob("*.md"))


async def test_the_document_waits_for_the_child_process(worker, monkeypatch):
    seen = []

    async def ensure(boundary, roots, host, settings, config, *, semaphore, health):
        seen.append(len(documents(worker)))
        return None

    monkeypatch.setattr(diarize, "ensure", ensure)
    assert worker.step()  # starts the child, writes nothing yet
    assert documents(worker) == []
    assert not records(worker.roots.state / "interactions")

    task = worker.take_diarize_task()
    assert task is not None
    await task
    assert worker.step()  # no record came, so publish with fallback names
    assert len(documents(worker)) == 1
    assert records(worker.roots.state / "interactions")[0]["outcome"] == "ok"
    # One child per interaction: the pass does not spawn a second one.
    assert worker.step() is False
    assert seen == [0]


async def test_a_child_that_never_makes_a_record_still_gives_a_document(
    worker, monkeypatch
):
    async def ensure(boundary, roots, host, settings, config, *, semaphore, health):
        diarize.failed(boundary, "no models", health)
        return None

    monkeypatch.setattr(diarize, "ensure", ensure)
    assert worker.step()
    await worker.take_diarize_task()
    assert worker.step()

    document = documents(worker)[0].read_text()
    assert "**Others:**" in document  # a desktop sys line with no cluster
    assert "diarization" not in document
    fault = json.loads((worker.roots.run / "health/pipeline.json").read_text())
    assert [entry["code"] for entry in fault["faults"]] == ["diarization-unavailable"]
    assert records(worker.roots.state / "interactions")[0]["outcome"] == "ok"


async def test_an_existing_record_is_reused_without_a_child(worker, monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("the child must not run")

    monkeypatch.setattr(diarize, "ensure", boom)
    monkeypatch.setattr(
        diarize,
        "existing",
        lambda *args, **kwargs: diarize.DiarizationRecord(
            ts=clock.iso(),
            input="line-0",
            outcome="ok",
            channel="sys",
            start=clock.iso(),
            end=clock.iso(),
            clusters={
                "c0": ClusterInfo(label="Alice", name="Alice", score=0.9, duration_s=9)
            },
            segments=[Segment(cluster="c0", start_s=0, end_s=9)],
        ),
    )
    assert worker.step()
    assert worker.take_diarize_task() is None
    assert "**Alice:**" in documents(worker)[0].read_text()


# --- point 3: a bad own document fails the interaction, not the service ---


async def test_corrupt_front_matter_fails_the_interaction(worker, monkeypatch):
    worker.diarize = diarize.Settings(enabled=True)

    def boom(*args, **kwargs):
        raise ValueError("bad front matter\nhere")

    monkeypatch.setattr(batch, "document_of", boom)
    assert worker.step()  # no traceback, a failed record instead
    record = records(worker.roots.state / "interactions")[0]
    assert record["outcome"] == "failed"
    assert record["error"] == "bad front matter here"


# --- point 4b: shutdown cancels the child task ---


async def test_shutdown_cancels_the_diarization_task(monkeypatch):
    began = asyncio.Event()
    cancelled = asyncio.Event()

    async def child():
        began.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class FakeView:
        def refresh(self):
            pass

        async def close(self):
            pass

    class FakeWorker:
        def __init__(self, settings, roots):
            self.view = FakeView()
            self.diarize_task = asyncio.create_task(child())

        def take_diarize_task(self):
            task, self.diarize_task = self.diarize_task, None
            return task

        def step(self):
            return False

    monkeypatch.setattr(service, "Worker", FakeWorker)
    runner = asyncio.create_task(service.run(InteractionsConfig()))
    await began.wait()
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    assert cancelled.is_set()


# --- point 6: the child lock belongs to one event loop ---


def test_the_child_lock_is_per_loop():
    async def grab():
        return service.diarize_lock()

    first = asyncio.run(grab())
    second = asyncio.run(grab())
    assert first is not second


# --- point 5: a failed record does not erase the child's message ---


async def test_a_failed_record_keeps_the_childs_own_message(worker, monkeypatch):
    async def ensure(boundary, roots, host, settings, config, *, semaphore, health):
        diarize.failed(boundary, "no models", health)
        return None

    monkeypatch.setattr(diarize, "ensure", ensure)
    assert worker.step()
    await worker.take_diarize_task()
    assert worker.step()

    faults = json.loads((worker.roots.run / "health/pipeline.json").read_text())[
        "faults"
    ]
    assert [fault["code"] for fault in faults] == ["diarization-unavailable"]
    assert faults[0]["message"].endswith("failed: no models")


async def test_a_stale_failed_record_reports_its_own_error(worker, monkeypatch):
    monkeypatch.setattr(
        diarize,
        "existing",
        lambda *args, **kwargs: diarize.DiarizationRecord(
            ts=clock.iso(),
            input="line-0",
            outcome="failed",
            channel="sys",
            start=clock.iso(),
            end=clock.iso(),
            error="the model files are gone",
        ),
    )
    assert worker.step()
    faults = json.loads((worker.roots.run / "health/pipeline.json").read_text())[
        "faults"
    ]
    assert faults[0]["message"].endswith("failed: the model files are gone")


# --- point 7: the child seam ---


def test_the_child_is_the_odsodctl_next_to_the_interpreter(monkeypatch):
    """The unit PATH lacks the tool venv, so a bare `odsodctl` is not found."""
    monkeypatch.setenv("PATH", "/usr/bin")
    boundary = Boundary(
        id="i", start=NOW, end=NOW, meeting=None, end_cause=None, inputs=[]
    )

    argv = diarize.command(boundary, "test-host", "sys", C)

    assert argv[0] == str(Path(sys.executable).with_name("odsodctl"))


@pytest.mark.looptime(False)
async def test_a_timed_out_child_is_killed_with_its_group(tmp_path):
    marker = tmp_path / "pid"
    argv = ["/bin/sh", "-c", f"echo $$ > {marker}; sleep 30"]

    error = await diarize.child(argv, 0.3)

    assert error is not None and "timed out" in error
    pid = int(marker.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_one_child_at_a_time(monkeypatch):
    running = []
    seen = []

    async def slow(argv, timeout):
        running.append(1)
        seen.append(len(running))
        await asyncio.sleep(0.01)
        running.pop()
        return "boom"

    monkeypatch.setattr(diarize, "child", slow)
    monkeypatch.setattr(diarize, "existing", lambda *args, **kwargs: None)
    settings = diarize.Settings(enabled=True, max_attempts=1)
    record = diarize.DiarizationRecord(
        ts=clock.iso(),
        input="i",
        outcome="empty",
        channel="sys",
        start=clock.iso(),
        end=clock.iso(),
    )
    health = healthfile.HealthFile(
        paths.roots().run / "health/pipeline.json", "pipeline"
    )
    boundary = Boundary(
        id="i", start=NOW, end=NOW, meeting=None, end_cause=None, inputs=[]
    )
    lock = service.diarize_lock()

    async def one():
        return await diarize.ensure(
            boundary,
            paths.roots(),
            "test-host",
            settings,
            C,
            semaphore=lock,
            health=health,
        )

    monkeypatch.setattr(diarize, "existing", lambda *args, **kwargs: record)
    await asyncio.gather(one(), one())
    assert seen == [1, 1]


async def test_the_warning_clears_on_the_next_good_run(monkeypatch):
    settings = diarize.Settings(enabled=True, max_attempts=1)
    health = healthfile.HealthFile(
        paths.roots().run / "health/pipeline.json", "pipeline"
    )
    boundary = Boundary(
        id="i", start=NOW, end=NOW, meeting=None, end_cause=None, inputs=[]
    )
    record = diarize.DiarizationRecord(
        ts=clock.iso(),
        input="i",
        outcome="ok",
        channel="sys",
        start=clock.iso(),
        end=clock.iso(),
    )

    async def boom(argv, timeout):
        return "no models"

    monkeypatch.setattr(diarize, "child", boom)
    monkeypatch.setattr(diarize, "existing", lambda *args, **kwargs: None)
    assert (
        await diarize.ensure(
            boundary,
            paths.roots(),
            "test-host",
            settings,
            C,
            semaphore=asyncio.Semaphore(1),
            health=health,
        )
        is None
    )
    assert [fault.code for fault in health.faults] == [diarize.CODE]

    async def fine(argv, timeout):
        return None

    monkeypatch.setattr(diarize, "child", fine)
    monkeypatch.setattr(diarize, "existing", lambda *args, **kwargs: record)
    result = await diarize.ensure(
        boundary,
        paths.roots(),
        "test-host",
        settings,
        C,
        semaphore=asyncio.Semaphore(1),
        health=health,
    )
    assert result is not None and result.outcome == "ok"
    assert health.faults == []


async def test_a_skipped_interaction_starts_no_child(worker, monkeypatch):
    worker.view.data["utterances/ambient"] = worker.view.data["utterances/ambient"][:1]
    worker.view.data["text"] = worker.view.data["text"][:1]

    async def boom(*args, **kwargs):
        raise AssertionError("a skipped interaction needs no child")

    monkeypatch.setattr(diarize, "existing", boom)
    monkeypatch.setattr(diarize, "ensure", boom)
    assert worker.step()
    assert worker.take_diarize_task() is None
    assert records(worker.roots.state / "interactions")[0]["outcome"] == "skipped"


async def test_diarization_off_leaves_the_document_as_it_was(worker):
    worker.diarize = diarize.Settings(enabled=False)
    assert worker.step()
    assert worker.take_diarize_task() is None

    document = documents(worker)[0].read_text()
    assert "diarization" not in document
    assert "spk:" not in document
    assert "<!-- id:line-0 -->" in document
    assert parse_front_matter(document).diarization is None
    assert records(worker.roots.state / "interactions")[0]["outcome"] == "ok"
