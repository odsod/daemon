"""Line naming: cluster assignment, the channel rules and the precedence."""

from datetime import UTC, datetime, timedelta

import pytest

from odsod_daemon.components.diarization.contract import (
    ClusterInfo,
    DiarizationRecord,
    Segment,
)
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.speakers import (
    OTHERS,
    ROOM,
    Voices,
    assign,
    browser_seconds,
    name,
    speaker,
    vote,
)
from odsod_daemon.lib import clock

NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)
C = InteractionsConfig()


def stamp(seconds=0):
    return clock.iso(NOW + timedelta(seconds=seconds))


def segment(cluster, start, end):
    return Segment(cluster=cluster, start_s=start, end_s=end)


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


def meeting(**extra):
    return event("meeting-start", -60, platform="meet", code="x", **extra)


def clusters(*labels):
    return {
        f"c{index}": ClusterInfo(label=label, duration_s=10)
        for index, label in enumerate(labels)
    }


# --- assign(): moved here from diarization.match (ADR-0016 step 6) ---

SEGMENTS = [segment("c0", 0, 10), segment("c1", 12, 20), segment("c2", 30, 40)]


@pytest.mark.parametrize(
    "line,expected",
    [
        ((2, 4), "c0"),
        ((8, 13), "c0"),
        ((8, 14.5), "c1"),
        ((11, 14), "c1"),
        ((20.5, 21), "c1"),
        ((21.1, 22), None),
        ((21.5, 22), None),
        ((45, 50), None),
        ((27.9, 28.5), None),
    ],
)
def test_assign_takes_the_greatest_overlap_else_the_nearest(line, expected):
    assert assign([line], SEGMENTS) == [expected]


def test_assign_names_a_line_whose_padded_edge_only_touches_a_turn():
    # The padded edge reaches exactly the end of the turn, and the other way
    # round: a turn starts exactly at the padded end of the line.
    assert assign([(10.2, 12)], [segment("c0", 0, 10)]) == ["c0"]
    assert assign([(9, 11.8)], [segment("c0", 12, 20)]) == ["c0"]


def test_assign_reads_a_nested_turn_by_its_own_end():
    # pyannote emits nested turns: c1 sits inside c0.
    nested = [segment("c0", 0, 10), segment("c1", 2, 5)]
    assert assign([(6, 9)], nested) == ["c0"]
    assert assign([(10.5, 11)], nested) == ["c0"]


def test_assign_measures_the_nearest_gap_without_the_pad():
    # 1.1 s past c1: inside the padded 1.2 s reach, outside the 1.0 s rule.
    assert assign([(21.1, 22)], SEGMENTS) == [None]


def test_assign_pads_the_line_before_it_meets_a_turn():
    assert assign([(27.9, 28.5)], SEGMENTS) == [None]
    assert assign([(27.9, 28.6)], SEGMENTS, pad_s=1.5) == ["c2"]


def test_assign_gives_no_cluster_without_segments():
    assert assign([(0, 10), (20, 30)], []) == [None, None]


def test_assign_sums_the_segments_of_one_cluster():
    segments = [segment("c0", 0, 5), segment("c1", 5, 8), segment("c0", 8, 12)]
    assert assign([(1, 7)], segments) == ["c0"]


# --- Voices ---


def test_voices_of_an_ok_record_only():
    good = DiarizationRecord(
        ts=stamp(),
        input="i",
        outcome="ok",
        channel="sys",
        start=stamp(),
        end=stamp(10),
        clusters=clusters("Alice"),
        segments=[segment("c0", 0, 10)],
    )
    voices = Voices.of(good)
    assert list(voices.clusters) == ["c0"]
    assert voices.label("c0") == "Alice" and voices.label("c9") is None

    for outcome in ("empty", "expired", "failed"):
        assert Voices.of(good.model_copy(update={"outcome": outcome})) == Voices()
    assert Voices.of(None) == Voices()


# --- the channel rules ---


def test_a_desktop_mic_is_the_owner_even_with_a_cluster():
    line = utterance(channel="mic")
    voices = Voices(clusters=clusters("Alice"), segments=[segment("c0", 0, 10)])
    assert name([dict(line)], NOW, None, [], C, voices=voices)[0]["name"] == "Owner"


def test_a_recorder_mic_takes_the_cluster_label_or_room():
    line = dict(utterance(channel="mic"))
    voices = Voices(
        clusters=clusters("Alice", "Speaker 2"),
        segments=[segment("c0", 0, 10), segment("c1", 10, 20)],
    )
    second = dict(line, id="mic-10", start=stamp(10), end=stamp(20))
    lines = name([line, second], NOW, None, [], C, ROOM, recorder=True, voices=voices)
    assert [line["name"] for line in lines] == ["Alice", "Speaker 2"]
    assert [line["cluster"] for line in lines] == ["c0", "c1"]
    # Without diarization, and with diarization that named nothing, it is Room.
    assert name([dict(line)], NOW, None, [], C, ROOM, recorder=True)[0]["name"] == ROOM
    unnamed = Voices(clusters=clusters("Speaker 1"), segments=[segment("c0", 0, 10)])
    assert (
        name([dict(line)], NOW, None, [], C, ROOM, recorder=True, voices=unnamed)[0][
            "name"
        ]
        == "Speaker 1"
    )


def test_a_sys_line_with_no_meeting_falls_back_to_its_cluster():
    line = utterance()
    voices = Voices(clusters=clusters("Alice"), segments=[segment("c0", 0, 10)])
    assert name([dict(line)], NOW, None, [], C, voices=voices)[0]["name"] == "Alice"
    assert name([dict(line)], NOW, None, [], C)[0]["name"] == OTHERS


# --- the precedence of ADR-0016 step 6 ---


def browser_events(names, seconds=-5):
    return [
        meeting(),
        event("speaking", seconds, platform="meet", code="x", names=names),
    ]


@pytest.mark.parametrize(
    "precedence,browser,label,expected",
    [
        # signals_first: the browser first, then the print or Speaker N.
        ("signals_first", "Alice", "Bob", "Alice"),
        ("signals_first", None, "Bob", "Bob"),
        ("signals_first", None, "Speaker 1", "Speaker 1"),
        ("signals_first", None, None, OTHERS),
        ("signals_first", "Alice", None, "Alice"),
        # voiceprint_first: the print first, then the browser, then the label
        # (`Speaker N`) and finally Others.
        ("voiceprint_first", "Alice", "Bob", "Alice"),
        ("voiceprint_first", "Alice", None, "Alice"),
        ("voiceprint_first", "Alice", "Speaker 1", "Alice"),
        ("voiceprint_first", None, "Speaker 1", "Speaker 1"),
        ("voiceprint_first", None, None, OTHERS),
    ],
)
def test_a_sys_line_follows_the_precedence(precedence, browser, label, expected):
    config = InteractionsConfig(speaker_precedence=precedence)
    meeting_record = meeting()
    events = [meeting_record] + (
        [event("speaking", -5, platform="meet", code="x", names=[browser])]
        if browser
        else []
    )
    line = utterance()
    voices = (
        Voices(clusters=clusters(label), segments=[segment("c0", 0, 10)])
        if label
        else None
    )
    lines = name(
        [dict(line)],
        NOW,
        meeting_record,
        events,
        config,
        voices=voices,
        recorder=False,
    )
    assert lines[0]["name"] == expected


@pytest.mark.parametrize(
    "precedence,browser,expected",
    [
        ("voiceprint_first", "Alice", "Bob"),
        ("voiceprint_first", None, "Bob"),
        ("signals_first", "Alice", "Alice"),
        ("signals_first", None, "Bob"),
    ],
)
def test_voiceprint_first_puts_a_named_print_before_the_browser(
    precedence, browser, expected
):
    config = InteractionsConfig(speaker_precedence=precedence)
    meeting_record = meeting()
    events = [meeting_record]
    if browser:
        events.append(event("speaking", -5, platform="meet", code="x", names=[browser]))
    voices = Voices(
        clusters={"c0": ClusterInfo(label="Bob", name="Bob", duration_s=10)},
        segments=[segment("c0", 0, 10)],
    )
    lines = name(
        [dict(utterance())], NOW, meeting_record, events, config, voices=voices
    )
    assert lines[0]["name"] == expected


def test_a_desktop_mic_line_gets_no_cluster():
    """A desktop root diarizes sys only (ADR-0028): the owner keeps no spk."""
    mic = dict(utterance(channel="mic"), id="mic-0")
    voices = Voices(clusters=clusters("Alice"), segments=[segment("c0", 0, 10)])
    lines = name([mic], NOW, None, [], C, voices=voices)
    assert "cluster" not in lines[0]
    assert lines[0]["name"] == "Owner"

    # A recorder's mic is the diarized channel, so it does carry one.
    lines = name([dict(mic)], NOW, None, [], C, ROOM, recorder=True, voices=voices)
    assert lines[0]["cluster"] == "c0" and lines[0]["name"] == "Alice"


def test_cluster_vote_takes_the_browser_name_at_sixty_percent():
    config = InteractionsConfig(speaker_precedence="cluster_vote")
    meeting_record = meeting()
    starts = [event("speaking", -5, platform="meet", code="x", names=["Alice"])]
    events = [meeting_record, *starts]
    voices = Voices(clusters=clusters("Bob"), segments=[segment("c0", 0, 30)])
    first, second = utterance(0), utterance(10)
    third = dict(utterance(20), id="sys-20")
    lines = name(
        [dict(first), dict(second), dict(third)],
        NOW,
        meeting_record,
        events,
        config,
        voices=voices,
    )
    # Alice speaks for the whole cluster: 100% of its browser-covered time.
    assert [line["name"] for line in lines] == ["Alice", "Alice", "Alice"]

    # Alice for the first line only, then the browser names nobody: with less
    # than 60% of the cluster's covered time the vote names no one.
    events = [
        meeting_record,
        event("speaking", -5, platform="meet", code="x", names=["Alice"]),
        event("speaking", 5, platform="meet", code="x", names=["Bob"]),
        event("speaking", 15, platform="meet", code="x", names=[]),
    ]
    lines = name(
        [dict(first), dict(second), dict(third)],
        NOW,
        meeting_record,
        events,
        config,
        voices=voices,
    )
    # Alice holds less than 60% of the cluster, so the vote names nobody and
    # the cluster's print ("Bob") names every line.
    assert [line["name"] for line in lines] == ["Bob", "Bob", "Bob"]
    assert vote({"Alice": 5.0, "Bob": 4.0}) is None
    assert vote({"Alice": 4.0, "Bob": 6.0}) == "Bob"
    assert vote({}) is None


def test_browser_seconds_skips_the_owner_and_owner_aliases():
    config = InteractionsConfig(owner_name="Oscar", owner_aliases=["Oscar Tile"])
    record = meeting()
    events = [
        record,
        event("speaking", -5, platform="meet", code="x", names=["Oscar", "Alice"]),
    ]
    totals = browser_seconds(utterance(), record, events, config)
    assert list(totals) == ["Alice"]
    # The line is 0-10 and padded by 0.5 s, so Alice covers 11 s of it.
    assert totals["Alice"] == pytest.approx(11.0)


def test_speaker_keeps_its_old_signature_and_answer():
    """The v1 call: no diarization, one browser name or Others."""
    record = meeting()
    events = [
        record,
        event("speaking", -1, platform="meet", code="x", names=["Owner", "Alice"]),
    ]
    assert speaker(utterance(), record, events, C) == "Alice"
    assert speaker(utterance(), None, events, C) == OTHERS
    assert (
        speaker(utterance(channel="mic"), None, events, C, ROOM, recorder=True) == ROOM
    )


def test_a_line_carries_its_cluster_for_the_comment():
    line = utterance()
    voices = Voices(clusters=clusters("Alice"), segments=[segment("c0", 0, 10)])
    lines = name([dict(line)], NOW, None, [], C, voices=voices)
    assert lines[0]["cluster"] == "c0"
