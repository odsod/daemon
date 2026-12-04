"""Pure matching: vectors, linking and labels."""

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


def cluster(ident, vector, duration=10.0, first=0.0):
    return match.Cluster(
        id=ident,
        embedding=np.array(vector, dtype=np.float32),
        duration_s=duration,
        first_s=first,
    )


def segment(cluster_id, start, end):
    return Segment(start_s=start, end_s=end, cluster=cluster_id)


def test_merge_glues_near_copies_of_one_centroid():
    clusters = [
        cluster("c0", [1.0, 0.0], duration=15.0, first=0.0),
        cluster("c1", [0.99, 0.1], duration=5.0, first=15.0),
    ]
    segments = [segment("c0", 0.0, 15.0), segment("c1", 15.0, 20.0)]

    merged, found = match.merge(clusters, segments, 0.5)

    assert [item.id for item in merged] == ["c0"]
    assert merged[0].duration_s == 20.0
    assert [item.cluster for item in found] == ["c0", "c0"]


def test_merge_keeps_distant_centroids_apart():
    clusters = [cluster("c0", [1.0, 0.0]), cluster("c1", [0.0, 1.0])]
    segments = [segment("c0", 0.0, 10.0), segment("c1", 10.0, 20.0)]

    merged, found = match.merge(clusters, segments, 0.5)

    assert [item.id for item in merged] == ["c0", "c1"]
    assert [item.cluster for item in found] == ["c0", "c1"]
    # One cluster cannot merge with anything.
    single = [cluster("c0", [1.0, 0.0])]
    assert match.merge(single, segments[:1], 0.5)[0][0].id == "c0"


def test_the_merged_centroid_weighs_by_duration():
    clusters = [
        cluster("c0", [1.0, 0.0], duration=30.0),
        cluster("c1", [1.0, 1.0], duration=10.0),
    ]
    segments = [segment("c0", 0.0, 30.0), segment("c1", 30.0, 40.0)]

    merged, _found = match.merge(clusters, segments, 0.5)

    # 30 s of [1, 0] and 10 s of the unit vector [1, 1] / sqrt(2).
    expected = np.array([30.0 + 10.0 / 2**0.5, 10.0 / 2**0.5])
    assert np.allclose(merged[0].embedding, expected / np.linalg.norm(expected))


def test_merged_ids_are_numbered_by_first_speech():
    clusters = [
        cluster("c0", [0.0, 1.0], first=20.0),
        cluster("c1", [1.0, 0.0], first=0.0),
        cluster("c2", [0.99, 0.05], first=10.0),
    ]
    segments = [
        segment("c1", 0.0, 10.0),
        segment("c2", 10.0, 20.0),
        segment("c0", 20.0, 30.0),
    ]

    merged, found = match.merge(clusters, segments, 0.5)

    assert [item.id for item in merged] == ["c0", "c1"]
    assert [item.first_s for item in merged] == [0.0, 20.0]
    assert [item.cluster for item in found] == ["c0", "c0", "c1"]
