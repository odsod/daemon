"""Speaker diarization and voice embeddings through sherpa-onnx (ADR-0028).

``sherpa_onnx`` ships in the optional ``diarize`` extra and is imported inside
the constructors, so the package imports, the CLI and every other component
work without the extra.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from odsod_daemon.lib import audio

# The embedding extractor needs a little audio before it answers; pad a short
# clip with zeros rather than fail the whole run.
MIN_EMBED_S = 0.5


class EngineUnavailable(RuntimeError):
    """The diarize extra is not installed."""


@dataclass(frozen=True)
class Turn:
    """One segment of one cluster, in seconds from the chunk start."""

    start_s: float
    end_s: float
    cluster: int


class Diarizer(Protocol):
    """What the pipeline needs from a diarization engine."""

    def turns(self, samples: np.ndarray) -> list[Turn]: ...

    def embed(self, samples: np.ndarray) -> np.ndarray: ...


def _sherpa() -> Any:
    try:
        import sherpa_onnx
    except ImportError as error:
        raise EngineUnavailable(
            "sherpa-onnx is not installed; install the diarize extra"
        ) from error
    return sherpa_onnx


def _padded(samples: np.ndarray) -> np.ndarray:
    needed = int(MIN_EMBED_S * audio.SAMPLE_RATE)
    if len(samples) >= needed:
        return samples
    return np.concatenate([samples, np.zeros(needed - len(samples), np.float32)])


class SherpaDiarizer:
    """pyannote segmentation plus one embedding model, on the CPU."""

    def __init__(
        self,
        *,
        segmentation: Path,
        embedding: Path,
        threads: int,
        cluster_threshold: float,
        min_duration_on_s: float | None = None,
        min_duration_off_s: float | None = None,
    ) -> None:
        sherpa_onnx = _sherpa()
        # A missing knob keeps the sherpa-onnx default (0.3 s and 0.5 s).
        merge: dict[str, float] = {}
        if min_duration_on_s is not None:
            merge["min_duration_on"] = min_duration_on_s
        if min_duration_off_s is not None:
            merge["min_duration_off"] = min_duration_off_s
        self._diarizer = sherpa_onnx.OfflineSpeakerDiarization(
            sherpa_onnx.OfflineSpeakerDiarizationConfig(
                segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                    pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                        model=str(segmentation)
                    ),
                    num_threads=threads,
                ),
                embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(embedding), num_threads=threads
                ),
                clustering=sherpa_onnx.FastClusteringConfig(
                    num_clusters=-1, threshold=cluster_threshold
                ),
                **merge,
            )
        )
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(embedding), num_threads=threads
            )
        )

    def turns(self, samples: np.ndarray) -> list[Turn]:
        result = self._diarizer.process(samples)
        return [
            Turn(
                start_s=float(segment.start),
                end_s=float(segment.end),
                cluster=int(segment.speaker),
            )
            for segment in result.sort_by_start_time()
        ]

    def embed(self, samples: np.ndarray) -> np.ndarray:
        stream = self._extractor.create_stream()
        stream.accept_waveform(audio.SAMPLE_RATE, _padded(samples))
        stream.input_finished()
        return np.asarray(self._extractor.compute(stream), dtype=np.float32)
