"""Pure matching: vectors, linking, labels and line assignment."""

import numpy as np
import pytest

from odsod_daemon.components.diarization import match
from odsod_daemon.components.diarization.contract import Segment


def piece(cluster, vector, duration=10.0, first=0.0):
    return match.Piece(
        cluster=cluster,
        embedding=np.array(vector, dtype=np.float32),
        duration_s=duration,
        first_s=first,
    )


def segment(cluster, start, end):
    return Segment(cluster=cluster, start_s=start, end_s=end)


def test_l2norm_gives_unit_length_and_keeps_zeros():
    assert np.allclose(match.l2norm(np.array([3.0, 4.0])), [0.6, 0.8])
    assert np.array_equal(match.l2norm(np.zeros(3)), np.zeros(3))


def test_cosine_ignores_length_and_reads_zeros_as_no_similarity():
    unit = match.l2norm(np.array([1.0, 0.0]))
    assert match.cosine(unit, unit) == pytest.approx(1.0)
    assert match.cosine(unit, match.l2norm(np.array([-1.0, 0.0]))) == pytest.approx(
        -1.0
    )
    assert match.cosine(unit, match.l2norm(np.array([0.0, 1.0]))) == pytest.approx(0.0)
    assert match.cosine(np.zeros(2), unit) == 0.0
    assert match.cosine(np.array([2.0, 0.0]), unit) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "vectors,weights,expected",
    [
        ([[1, 0]], [5], [1, 0]),
        ([[1, 0], [0, 1]], [1, 1], [2**-0.5, 2**-0.5]),
        ([[1, 0], [0, 1]], [3, 1], [3 / 10**0.5, 1 / 10**0.5]),
    ],
)
def test_centroid_is_weighted_and_normalized(vectors, weights, expected):
    got = match.centroid([np.array(v, dtype=float) for v in vectors], weights)
    assert np.allclose(got, expected, atol=1e-6)


def test_centroid_rejects_no_vectors_or_bad_weights():
    with pytest.raises(ValueError):
        match.centroid([], [])
    with pytest.raises(ValueError):
        match.centroid([np.ones(2)], [0])
    with pytest.raises(ValueError):
        match.centroid([np.ones(2)], [1, 2])
    # A negative weight would push the mean the other way.
    with pytest.raises(ValueError, match="zero or more"):
        match.centroid([np.ones(2), np.zeros(2)], [2.0, -1.0])


@pytest.mark.parametrize(
    "scores,expected",
    [
        ({}, None),
        ({"Alice": 0.4}, None),
        ({"Alice": 0.7}, "Alice"),
        ({"Alice": 0.7, "Bob": 0.75}, "Bob"),
        ({"Alice": 0.7, "Bob": 0.6}, "Alice"),
        ({"Alice": 0.7, "Bob": 0.68}, None),
        ({"Alice": 0.65, "Bob": 0.62}, None),
    ],
)
def test_choose_needs_the_threshold_and_the_margin(scores, expected):
    assert match.choose(scores, 0.6, 0.05) == expected


def test_link_numbers_one_chunk_by_first_speech():
    link = match.link(
        [[piece("0", [1, 0], first=0), piece("1", [0, 1], first=30)]], 0.8
    )
    assert [cluster.id for cluster in link.clusters] == ["c0", "c1"]
    assert link.maps == [{"0": "c0", "1": "c1"}]


def test_link_numbers_by_first_speech_not_by_input_order():
    link = match.link(
        [[piece("late", [1, 0], first=30), piece("early", [0, 1], first=2)]], 0.8
    )
    assert link.maps == [{"late": "c1", "early": "c0"}]


def test_link_reuses_a_voice_across_chunks_and_adds_its_duration():
    link = match.link(
        [[piece("0", [1, 0], duration=10, first=0)], [piece("0", [1, 0], 5, 600)]],
        0.8,
    )
    assert [cluster.id for cluster in link.clusters] == ["c0"]
    assert link.clusters[0].duration_s == 15
    assert link.maps == [{"0": "c0"}, {"0": "c0"}]


def test_link_keeps_two_close_pieces_of_one_chunk_apart():
    """The engine already split them; linking must not merge them back."""
    chunk = [piece("0", [1, 0], first=0), piece("1", [0.99, 0.1], first=20)]
    link = match.link([chunk], 0.7)
    assert [cluster.id for cluster in link.clusters] == ["c0", "c1"]
    assert link.maps == [{"0": "c0", "1": "c1"}]


def test_link_lets_one_prior_voice_take_one_piece_per_chunk():
    first = [piece("0", [1, 0], first=0)]
    second = [piece("0", [1, 0], first=600), piece("1", [0.99, 0.1], first=620)]
    link = match.link([first, second], 0.7)
    assert [cluster.id for cluster in link.clusters] == ["c0", "c1"]
    assert link.maps[1] == {"0": "c0", "1": "c1"}


def test_link_keeps_voices_apart_below_the_threshold():
    link = match.link(
        [[piece("0", [1, 0], first=0)], [piece("0", [0, 1], first=600)]], 0.8
    )
    assert [cluster.id for cluster in link.clusters] == ["c0", "c1"]
    assert link.maps[1] == {"0": "c1"}


def test_link_centroid_follows_the_longer_piece():
    long = match.l2norm(np.array([1.0, 0.0]))
    short = match.l2norm(np.array([1.0, 0.2]))
    link = match.link(
        [[piece("0", long, duration=9, first=0)], [piece("0", short, 1, 600)]], 0.8
    )
    centre = link.clusters[0].embedding
    assert np.allclose(centre, match.l2norm(9 * long + short), atol=1e-6)
    assert match.cosine(centre, long) > match.cosine(centre, short)


def test_link_refuses_a_cluster_without_duration():
    with pytest.raises(ValueError, match="no duration"):
        match.link([[piece("0", [1, 0], duration=0)]], 0.8)


def test_link_keeps_one_centroid_per_voice_and_no_chunks():
    assert match.link([], 0.8).clusters == []
    link = match.link([[], []], 0.8)
    assert link.clusters == [] and link.maps == [{}, {}]


@pytest.mark.parametrize(
    "names,expected",
    [
        ([], []),
        (["Alice", "Bob"], ["Alice", "Bob"]),
        ([None, None], ["Speaker 1", "Speaker 2"]),
        ([None, "Alice", None], ["Speaker 1", "Alice", "Speaker 2"]),
    ],
)
def test_display_labels_name_the_nth_unnamed_voice(names, expected):
    assert match.display_labels(names) == expected


SEGMENTS = [segment("c0", 0, 10), segment("c1", 12, 20), segment("c2", 30, 40)]


@pytest.mark.parametrize(
    "line,expected",
    [
        ((2, 4), "c0"),
        ((8, 13), "c0"),
        ((8, 14.5), "c1"),
        ((11, 14), "c1"),
        ((20.5, 21), "c1"),
        ((21.5, 22), None),
        ((45, 50), None),
        ((27.9, 28.5), None),
        ((21.1, 22), None),
    ],
)
def test_assign_takes_the_greatest_overlap_else_the_nearest(line, expected):
    assert match.assign([line], SEGMENTS) == [expected]


def test_assign_names_a_line_whose_padded_edge_only_touches_a_turn():
    # The padded edge reaches exactly the end of the turn, and the other way
    # round: a turn starts exactly at the padded end of the line.
    assert match.assign([(10.2, 12)], [segment("c0", 0, 10)]) == ["c0"]
    assert match.assign([(9, 11.8)], [segment("c0", 12, 20)]) == ["c0"]


def test_assign_reads_a_nested_turn_by_its_own_end():
    # pyannote emits nested turns: c1 sits inside c0.
    nested = [segment("c0", 0, 10), segment("c1", 2, 5)]
    assert match.assign([(6, 9)], nested) == ["c0"]
    assert match.assign([(10.5, 11)], nested) == ["c0"]


def test_assign_measures_the_nearest_gap_without_the_pad():
    # 1.1 s past c1: inside the padded 1.2 s reach, outside the 1.0 s rule.
    assert match.assign([(21.1, 22)], SEGMENTS) == [None]


def test_assign_pads_the_line_before_it_meets_a_turn():
    assert match.assign([(27.9, 28.5)], SEGMENTS) == [None]
    assert match.assign([(27.9, 28.6)], SEGMENTS, pad_s=1.5) == ["c2"]


def test_assign_gives_no_cluster_without_segments():
    assert match.assign([(0, 10), (20, 30)], []) == [None, None]


def test_assign_sums_the_segments_of_one_cluster():
    segments = [segment("c0", 0, 5), segment("c1", 5, 8), segment("c0", 8, 12)]
    assert match.assign([(1, 7)], segments) == ["c0"]
