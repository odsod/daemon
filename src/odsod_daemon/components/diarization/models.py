"""The pinned diarization models: pins, setup and paths (ADR-0028).

Two files make a setup: the pyannote segmentation model, which the release
ships inside a ``.tar.bz2``, and one speaker embedding model. The spike
(``docs/investigation/2026-12-03-diarization-models.md``) picked CAM++ and
measured the fp32 segmentation model; the archive's ``model.int8.onnx`` stays
unmeasured.

``setup_id`` covers the models and the clustering settings, so it identifies
one record. ``embedding_id`` covers the embedding model only, because that is
what makes two voice samples comparable (ADR-0028): the owner bench may retune
``cluster_threshold`` without throwing the harvested voices away.

A version bump is a pull request that edits this file.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.lib import download, paths
from odsod_daemon.lib.download import Pin

RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download"


@dataclass(frozen=True)
class Model:
    """One pinned ONNX file: the download that carries it, and what it must be.

    ``file`` is the pin's own name for a bare download, and the ONNX name
    inside the archive for a packed one.
    """

    pin: Pin
    file: str
    sha256: str
    size: int


def _bare(name: str, url: str, sha256: str, size: int) -> Model:
    """A model that is downloaded as its own ONNX file."""
    return Model(pin=Pin(name, url, sha256, size), file=name, sha256=sha256, size=size)


# Keyed by ``diarization.segmentation_model``. The archive's ONNX is stored as
# model.onnx, so only one segmentation model can be installed at a time.
SEGMENTATION: dict[str, Model] = {
    "pyannote-segmentation-3.0": Model(
        pin=Pin(
            name="sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
            url=f"{RELEASE}/speaker-segmentation-models"
            "/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
            sha256="24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488",
            size=6_958_444,
        ),
        file="model.onnx",
        sha256="220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079",
        size=5_992_913,
    ),
}

# Keyed by ``diarization.embedding_model``. The upstream tag for these assets
# really is spelled "speaker-recongition-models" (missing "n").
EMBEDDING: dict[str, Model] = {
    "campplus": _bare(
        name="3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
        url=f"{RELEASE}/speaker-recongition-models"
        "/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
        sha256="53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
        size=28_281_165,
    ),
    # YazSes's default; pinned to benchmark against it, not for live use.
    "eres2net-base": _bare(
        name="3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
        url=f"{RELEASE}/speaker-recongition-models"
        "/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
        sha256="f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498",
        size=39_593_762,
    ),
}

# Under state/models/, like the inference servers' files.
NAME = "diarization"


class SetupError(RuntimeError):
    """A pinned model could not be fetched or unpacked."""


class MissingModel(SetupError):
    """A pinned model is absent, or the config names one that is not pinned."""


def directory(roots: paths.Roots | None = None) -> Path:
    return (roots or paths.roots()).state / "models" / NAME


def segmentation_model(key: str) -> Model:
    model = SEGMENTATION.get(key)
    if model is None:
        raise MissingModel(
            f"no pinned segmentation model {key!r};"
            f" pinned: {', '.join(sorted(SEGMENTATION))}"
        )
    return model


def embedding_model(key: str) -> Model:
    model = EMBEDDING.get(key)
    if model is None:
        raise MissingModel(
            f"no pinned embedding model {key!r}; pinned: {', '.join(sorted(EMBEDDING))}"
        )
    return model


def segmentation_file(directory: Path, key: str) -> Path:
    return directory / segmentation_model(key).file


def embedding_file(directory: Path, key: str) -> Path:
    return directory / embedding_model(key).file


def intact(path: Path, model: Model) -> bool:
    """The file is there with its pinned size. The hash was checked on write."""
    return path.is_file() and path.stat().st_size == model.size


def ready(directory: Path, config: DiarizationConfig) -> bool:
    """Both models are in place. Does not read them."""
    return intact(
        segmentation_file(directory, config.segmentation_model),
        segmentation_model(config.segmentation_model),
    ) and download.present(directory, embedding_model(config.embedding_model).pin)


def setup_id(config: DiarizationConfig) -> str:
    """Fingerprint of the models and the settings that shape one record."""
    value = {
        "segmentation": config.segmentation_model,
        "embedding": embedding_id(config),
        "min_duration_on_s": config.min_duration_on_s,
        "min_duration_off_s": config.min_duration_off_s,
        "cluster_threshold": config.cluster_threshold,
        "cluster_merge_threshold": config.cluster_merge_threshold,
        "chunk_link_threshold": config.chunk_link_threshold,
        "max_chunk_s": config.max_chunk_s,
        "min_sample_s": config.min_sample_s,
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def embedding_id(config: DiarizationConfig) -> str:
    """Fingerprint of the embedding model alone, for samples and references."""
    pin = embedding_model(config.embedding_model).pin
    value = {"embedding": config.embedding_model, "sha256": pin.sha256}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def fetch(directory: Path, pin: Pin, progress: Callable[[str], None]) -> None:
    progress(f"downloading {pin.name} ({pin.size / 1e6:.1f} MB)")
    try:
        asyncio.run(download.fetch(directory, [pin]))
    except download.DownloadError as error:
        raise SetupError(str(error)) from error


def unpack(directory: Path, key: str, progress: Callable[[str], None]) -> None:
    """Take the ONNX out of the pinned archive, check it, keep it."""
    model = segmentation_model(key)
    tarball = directory / model.pin.name
    if not tarball.is_file():
        raise SetupError(f"{tarball}: file not found")
    staging = directory / f".{model.file}.part"
    staging.unlink(missing_ok=True)
    progress(f"unpacking {model.file}")
    try:
        with tarfile.open(tarball, "r:bz2") as archive:
            # The archive has one top directory; take the fp32 model only.
            member = next(
                (
                    item
                    for item in archive.getmembers()
                    if item.isfile() and item.name.endswith(f"/{model.file}")
                ),
                None,
            )
            if member is None:
                raise SetupError(f"{tarball.name}: no {model.file}")
            source = archive.extractfile(member)
            if source is None:
                raise SetupError(f"{tarball.name}: cannot read {member.name}")
            with staging.open("wb") as out:
                shutil.copyfileobj(source, out)
    except (tarfile.TarError, OSError) as error:
        staging.unlink(missing_ok=True)
        raise SetupError(f"{tarball.name}: {error}") from error
    if staging.stat().st_size != model.size or download.sha256(staging) != model.sha256:
        staging.unlink(missing_ok=True)
        raise SetupError(f"{tarball.name}: {model.file} does not match the pin")
    staging.replace(segmentation_file(directory, key))
    # The unpacked model is the pin from now on; the archive is 7 MB again.
    tarball.unlink(missing_ok=True)


def ensure(
    directory: Path,
    config: DiarizationConfig,
    progress: Callable[[str], None] = print,
) -> list[str]:
    """Make both models ready. Idempotent; return what changed."""
    segmentation = segmentation_model(config.segmentation_model)
    embedding = embedding_model(config.embedding_model)
    directory.mkdir(parents=True, exist_ok=True)
    changes: list[str] = []
    unpacked = segmentation_file(directory, config.segmentation_model)
    if not intact(unpacked, segmentation):
        if not download.present(directory, segmentation.pin):
            fetch(directory, segmentation.pin, progress)
            changes.append(f"downloaded {segmentation.pin.name}")
        unpack(directory, config.segmentation_model, progress)
        changes.append(f"unpacked {segmentation.file}")
    if not download.present(directory, embedding.pin):
        fetch(directory, embedding.pin, progress)
        changes.append(f"downloaded {embedding.pin.name}")
    return changes
