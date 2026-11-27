"""Bench setups reach the speech section, over the sandbox config seam."""

from __future__ import annotations

import json

from odsod_daemon.components.bench import sandbox, setups
from odsod_daemon.components.transcription import CONFIG_MODEL as Speech
from odsod_daemon.lib import paths

SETUP = {
    "name": "knobs",
    "kind": "asr",
    "cases": ["ambient"],
    "asr": {
        "model": "ggml-large-v3-turbo",
        "settings": {
            "ambient": {
                "no_speech_max": 0.6,
                "logprob_min": -1.0,
                "prompt_min_s": 5,
            }
        },
    },
}


def test_a_bench_setup_sets_the_three_speech_knobs(temp_root):
    """ADR-0012: the sandbox speech section loads the three ambient knobs."""
    roots = paths.roots()
    roots.config_file.write_text(
        json.dumps(
            {
                "common": {
                    "inference": {
                        "whisper_url": "http://127.0.0.1:1/v1/audio/transcriptions",
                        "llama_url": "http://127.0.0.1:1/v1/chat/completions",
                    }
                }
            }
        )
    )
    setup = setups.Setup.model_validate(SETUP)
    manifest = setups.manifest(setup, roots)
    base = temp_root / "sandbox"
    sandbox.build(base, roots, setup, manifest, [])

    written = json.loads((base / "config/config.json").read_text())["speech"]
    assert written["ambient"] == {
        "no_speech_max": 0.6,
        "logprob_min": -1.0,
        "prompt_min_s": 5,
    }
    speech = Speech.model_validate(written)
    assert speech.ambient.no_speech_max == 0.6
    assert speech.ambient.logprob_min == -1.0
    assert speech.ambient.prompt_min_s == 5
