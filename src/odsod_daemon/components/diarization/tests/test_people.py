"""The people file: entries, extra keys, and a bad file."""

import logging

import pytest

from odsod_daemon.components.diarization import people
from odsod_daemon.components.diarization.contract import VoiceRef
from odsod_daemon.lib import paths


@pytest.fixture
def roots(tmp_path):
    return paths.Roots(state=tmp_path / "s", run=tmp_path / "r", config=tmp_path)


def test_entries_keep_order_and_extra_keys(roots):
    (roots.config / "people.yaml").write_text(
        "- name: Alice Example\n"
        "  entity: '[[wiki/entities/alice-example]]'\n"
        "  aliases: [Alice]\n"
        "  voices:\n"
        "    - host: laptop\n"
        "      interaction: 20261203T090000.000Z\n"
        "      cluster: c1\n"
        "  owner: agents\n"
        "- name: Bob\n"
    )
    entries = people.load(roots)
    assert [person.name for person in entries] == ["Alice Example", "Bob"]
    assert entries[0].entity == "[[wiki/entities/alice-example]]"
    assert entries[0].aliases == ["Alice"]
    assert entries[0].voices == [
        VoiceRef(host="laptop", interaction="20261203T090000.000Z", cluster="c1")
    ]
    assert entries[0].model_extra == {"owner": "agents"}
    assert entries[1].entity is None
    assert entries[1].aliases == [] and entries[1].voices == []


@pytest.mark.parametrize("text", ["", "null\n", "# nothing yet\n"])
def test_an_empty_file_is_no_people(roots, text):
    (roots.config / "people.yaml").write_text(text)
    assert people.load(roots) == []


@pytest.mark.parametrize("text", ["false\n", "0\n", "just a string\n"])
def test_a_scalar_file_is_not_an_empty_file(roots, text):
    (roots.config / "people.yaml").write_text(text)
    with pytest.raises(ValueError, match=r"people\.yaml"):
        people.load(roots)


@pytest.mark.parametrize(
    "voices",
    ["[laptop]", "laptop", "[{host: laptop}]", "[{host: h, interaction: i}]"],
)
def test_a_bad_voice_reference_raises(roots, voices):
    (roots.config / "people.yaml").write_text(f"- name: Alice\n  voices: {voices}\n")
    with pytest.raises(ValueError, match=r"people\.yaml"):
        people.load(roots)


def test_no_file_is_empty(roots):
    assert people.load(roots) == []
    assert people.path(roots) is None
    assert people.current(roots) == []


@pytest.mark.parametrize("text", ["name: Alice\n", "- note: no name\n", "- [\n"])
def test_bad_yaml_raises(roots, text):
    (roots.config / "people.yaml").write_text(text)
    with pytest.raises(ValueError, match=r"people\.yaml"):
        people.load(roots)


def test_current_warns_and_gives_none_so_diarization_keeps_running(roots, caplog):
    (roots.config / "people.yaml").write_text("- [\n")
    with caplog.at_level(logging.WARNING):
        assert people.current(roots) == []
    assert "people.yaml" in caplog.text
    assert people.path(roots) == roots.config / "people.yaml"
