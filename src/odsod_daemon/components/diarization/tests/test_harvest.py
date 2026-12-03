"""Harvest selection: dictation clips, single-speaker lines, the budget."""

from datetime import UTC, datetime, timedelta

import pytest

from odsod_daemon.components.diarization import harvest
from odsod_daemon.lib import clock

BASE = datetime(2026, 12, 3, 9, tzinfo=UTC)


def stamp(seconds):
    return clock.iso(BASE + timedelta(seconds=seconds))


def dictation(seconds=0, length=10, ident=None, channel="dic"):
    return {
        "ts": stamp(seconds),
        "kind": "utterance",
        "id": ident or f"dic-{seconds}",
        "channel": channel,
        "start": stamp(seconds),
        "end": stamp(seconds + length),
    }


def line(seconds=0, length=10, ident=None, channel="sys"):
    return {
        "ts": stamp(seconds),
        "kind": "text",
        "input": ident or f"line-{seconds}",
        "channel": channel,
        "start": stamp(seconds),
        "end": stamp(seconds + length),
    }


def speaking(seconds, *names):
    return {
        "ts": stamp(seconds),
        "at": stamp(seconds),
        "kind": "speaking",
        "platform": "meet",
        "code": "abc",
        "names": list(names),
    }


def test_owner_takes_dictation_clips_long_enough():
    samples = harvest.owner(
        [dictation(0, 10), dictation(20, 1)], name="Owner", min_sample_s=1.5
    )
    assert [sample.input for sample in samples] == ["dic-0"]
    assert samples[0].name == "Owner" and samples[0].source == "owner"
    assert samples[0].start == stamp(0) and samples[0].end == stamp(10)
    assert samples[0].duration_s == 10


def test_owner_skips_done_clips_and_other_channels():
    records = [
        dictation(0, 10),
        dictation(20, 10, channel="mic"),
        dictation(40, 10, ident="done"),
    ]
    samples = harvest.owner(records, name="Owner", min_sample_s=1.5, done={"done"})
    assert [sample.input for sample in samples] == ["dic-0"]


def test_owner_goes_oldest_first():
    records = [dictation(30, 10), dictation(0, 10)]
    samples = harvest.owner(records, name="Owner", min_sample_s=1.0)
    assert [sample.input for sample in samples] == ["dic-0", "dic-30"]


def test_signal_takes_a_line_one_other_person_speaks_through():
    events = [speaking(0, "Alice"), speaking(60, "Bob")]
    samples = harvest.signal(
        [line(10, 20)], events, excluded={"Owner"}, min_sample_s=1.5
    )
    assert [(s.name, s.source, s.input) for s in samples] == [
        ("Alice", "signal", "line-10")
    ]


def test_signal_skips_a_line_where_the_speaker_changes():
    events = [speaking(0, "Alice"), speaking(15, "Bob")]
    assert (
        harvest.signal([line(10, 20)], events, excluded=set(), min_sample_s=1.0) == []
    )


def test_signal_holds_when_the_change_is_at_the_exclusive_end():
    events = [speaking(0, "Alice"), speaking(30, "Bob")]
    samples = harvest.signal([line(10, 20)], events, excluded=set(), min_sample_s=1.0)
    assert [sample.name for sample in samples] == ["Alice"]


def test_signal_skips_nobody_several_people_and_the_owner():
    events = [
        speaking(0, "Alice", "Bob"),
        speaking(40, "Owner"),
        speaking(80, "Alice"),
    ]
    lines = [line(10, 20), line(50, 20), line(90, 20)]
    samples = harvest.signal(lines, events, excluded={"owner"}, min_sample_s=1.0)
    assert [sample.input for sample in samples] == ["line-90"]


def test_signal_skips_lines_before_any_speaking_record():
    events = [speaking(20, "Alice")]
    assert harvest.signal([line(0, 10)], events, excluded=set(), min_sample_s=1.0) == []


def test_signal_skips_short_lines_done_lines_and_other_channels():
    events = [speaking(0, "Alice")]
    lines = [
        line(0, 1),
        line(100, 10, ident="done"),
        line(200, 10, channel="mic"),
    ]
    samples = harvest.signal(
        lines, events, excluded=set(), min_sample_s=1.5, done={"done"}
    )
    assert samples == []


def sample(ident, duration):
    return harvest.Sample(
        name="Owner",
        source="owner",
        start=stamp(0),
        end=stamp(duration),
        duration_s=duration,
        input=ident,
    )


@pytest.mark.parametrize(
    "budget,expected",
    [
        (None, ["a", "b", "c"]),
        (1, ["a"]),
        (10, ["a"]),
        (12, ["a", "b"]),
        (100, ["a", "b", "c"]),
    ],
)
def test_bounded_takes_the_first_samples_that_fit(budget, expected):
    samples = [sample("a", 6), sample("b", 6), sample("c", 3)]
    assert [s.input for s in harvest.bounded(samples, budget)] == expected
