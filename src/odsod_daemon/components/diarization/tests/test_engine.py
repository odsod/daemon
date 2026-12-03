"""The sherpa-onnx engine: lazy import, wiring, turns and embeddings."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from odsod_daemon.components.diarization import engine


class FakeSherpa(types.ModuleType):
    """The sliver of sherpa_onnx the engine uses, with recording stubs."""

    def __init__(self) -> None:
        super().__init__("sherpa_onnx")
        self.diarization: dict[str, Any] = {}
        self.extractor: dict[str, Any] = {}
        outer = self

        class Config:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class Diarization:
            def __init__(self, config: Any) -> None:
                outer.diarization["config"] = config

            def process(self, samples: np.ndarray) -> Any:
                outer.diarization["samples"] = samples
                return types.SimpleNamespace(
                    sort_by_start_time=lambda: [
                        types.SimpleNamespace(start=1.5, end=3.0, speaker=2),
                        types.SimpleNamespace(start=0.0, end=1.0, speaker=0),
                    ]
                )

        class Stream:
            def __init__(self) -> None:
                self.waveform: np.ndarray | None = None
                self.rate: float | None = None
                self.finished = False

            def accept_waveform(self, rate: float, waveform: np.ndarray) -> None:
                self.rate, self.waveform = rate, np.asarray(waveform)

            def input_finished(self) -> None:
                self.finished = True

        class Extractor:
            def __init__(self, config: Any) -> None:
                outer.extractor["config"] = config

            def create_stream(self) -> Stream:
                stream = Stream()
                outer.extractor["stream"] = stream
                return stream

            def compute(self, stream: Stream) -> list[float]:
                return [1.0, 2.0, 3.0]

        Diarization.__name__ = "OfflineSpeakerDiarization"
        Extractor.__name__ = "SpeakerEmbeddingExtractor"
        self.OfflineSpeakerDiarization = Diarization
        self.OfflineSpeakerDiarizationConfig = Config
        self.OfflineSpeakerSegmentationModelConfig = Config
        self.OfflineSpeakerSegmentationPyannoteModelConfig = Config
        self.SpeakerEmbeddingExtractorConfig = Config
        self.FastClusteringConfig = Config
        self.SpeakerEmbeddingExtractor = Extractor


@pytest.fixture
def fake_sherpa(monkeypatch: pytest.MonkeyPatch) -> FakeSherpa:
    module = FakeSherpa()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", module)
    return module


def build() -> engine.SherpaDiarizer:
    return engine.SherpaDiarizer(
        segmentation=Path("/models/segmentation.onnx"),
        embedding=Path("/models/embedding.onnx"),
        threads=4,
        cluster_threshold=1.0,
        min_duration_on_s=0.3,
        min_duration_off_s=0.5,
    )


def test_padded_keeps_long_audio_and_pads_short_audio():
    long = np.ones(16000, dtype=np.float32)
    assert engine._padded(long) is long

    padded = engine._padded(np.ones(100, dtype=np.float32))
    assert padded.size == int(engine.MIN_EMBED_S * 16000)
    assert float(padded.sum()) == 100


def test_a_missing_extra_raises_a_clear_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    with pytest.raises(engine.EngineUnavailable, match="diarize extra"):
        build()


def test_the_engine_carries_the_settings_into_sherpa(fake_sherpa: FakeSherpa):
    build()
    config = fake_sherpa.diarization["config"].kwargs
    assert config["min_duration_on"] == 0.3
    assert config["min_duration_off"] == 0.5
    assert config["clustering"].kwargs == {"num_clusters": -1, "threshold": 1.0}
    segmentation = config["segmentation"]
    assert segmentation.kwargs["num_threads"] == 4
    assert segmentation.kwargs["pyannote"].kwargs["model"] == (
        "/models/segmentation.onnx"
    )
    assert config["embedding"].kwargs["model"] == "/models/embedding.onnx"
    assert fake_sherpa.extractor["config"].kwargs["num_threads"] == 4


def test_turns_are_in_time_order_with_their_cluster(fake_sherpa: FakeSherpa):
    diarizer = build()
    audio = np.zeros(32000, dtype=np.float32)
    turns = diarizer.turns(audio)
    assert fake_sherpa.diarization["samples"] is audio
    assert turns == [
        engine.Turn(start_s=1.5, end_s=3.0, cluster=2),
        engine.Turn(start_s=0.0, end_s=1.0, cluster=0),
    ]


def test_embed_feeds_the_stream_and_returns_float32(fake_sherpa: FakeSherpa):
    diarizer = build()
    vector = diarizer.embed(np.ones(16000, dtype=np.float32))
    assert vector.dtype == np.float32
    assert list(vector) == [1.0, 2.0, 3.0]
    stream = fake_sherpa.extractor["stream"]
    assert stream.rate == 16000
    assert stream.finished is True
    assert stream.waveform is not None and stream.waveform.size == 16000
