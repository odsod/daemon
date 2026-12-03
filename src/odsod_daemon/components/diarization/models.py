"""The pinned diarization models: pins, setup and paths (ADR-0028).

Two files make a setup: the pyannote segmentation model, which the release
ships inside a ``.tar.bz2``, and one speaker embedding model. The spike
(``docs/investigation/2026-12-03-diarization-models.md``) picked CAM++ and
measured the fp32 segmentation model; the archive's ``model.int8.onnx`` stays
unmeasured.

A version bump is a pull request that edits this file.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import tarfile
from collections.abc import Callable
from pathlib import Path

from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.lib import download, paths
from odsod_daemon.lib.download import Pin

RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download"

# The upstream tag for the embedding assets really is spelled
# "speaker-recongition-models" (missing "n").
SEGMENTATION = Pin(
    name="sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
    url=f"{RELEASE}/speaker-segmentation-models"
    "/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
    sha256="24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488",
    size=6_958_444,
)
# Inside the archive, next to model.int8.onnx.
SEGMENTATION_FILE = "model.onnx"
SEGMENTATION_SHA256 = "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"
SEGMENTATION_SIZE = 5_992_913

# Keyed by ``diarization.embedding_model``.
EMBEDDING: dict[str, Pin] = {
    "campplus": Pin(
        name="3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
        url=f"{RELEASE}/speaker-recongition-models"
        "/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
        sha256="53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
        size=28_281_165,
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


def segmentation_file(directory: Path) -> Path:
    return directory / SEGMENTATION_FILE


def embedding_pin(key: str) -> Pin:
    pin = EMBEDDING.get(key)
    if pin is None:
        raise MissingModel(
            f"no pinned embedding model {key!r}; pinned: {', '.join(sorted(EMBEDDING))}"
        )
    return pin


def embedding_file(directory: Path, key: str) -> Path:
    return directory / embedding_pin(key).name


def ready(directory: Path, key: str) -> bool:
    """Both files are in place. Does not read them."""
    unpacked = segmentation_file(directory)
    return (
        unpacked.is_file()
        and unpacked.stat().st_size == SEGMENTATION_SIZE
        and download.present(directory, embedding_pin(key))
    )


def setup_id(config: DiarizationConfig) -> str:
    """Fingerprint of the models and settings that shape a record."""
    pin = EMBEDDING.get(config.embedding_model)
    value = {
        "segmentation": SEGMENTATION_SHA256,
        "embedding": config.embedding_model,
        "embedding_sha256": pin.sha256 if pin is not None else None,
        "min_duration_on_s": config.min_duration_on_s,
        "min_duration_off_s": config.min_duration_off_s,
        "cluster_threshold": config.cluster_threshold,
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def fetch(directory: Path, pin: Pin, progress: Callable[[str], None]) -> None:
    progress(f"downloading {pin.name} ({pin.size / 1e6:.1f} MB)")
    try:
        asyncio.run(download.fetch(directory, [pin]))
    except download.DownloadError as error:
        raise SetupError(str(error)) from error


def unpack(directory: Path, progress: Callable[[str], None]) -> None:
    """Take ``model.onnx`` out of the pinned archive, check it, keep it."""
    tarball = directory / SEGMENTATION.name
    if not tarball.is_file():
        raise SetupError(f"{tarball}: file not found")
    staging = directory / f".{SEGMENTATION_FILE}.part"
    staging.unlink(missing_ok=True)
    progress(f"unpacking {SEGMENTATION_FILE}")
    try:
        with tarfile.open(tarball, "r:bz2") as archive:
            # The archive has one top directory; take the fp32 model only.
            member = next(
                (
                    item
                    for item in archive.getmembers()
                    if item.isfile() and item.name.endswith(f"/{SEGMENTATION_FILE}")
                ),
                None,
            )
            if member is None:
                raise SetupError(f"{tarball.name}: no {SEGMENTATION_FILE}")
            source = archive.extractfile(member)
            if source is None:
                raise SetupError(f"{tarball.name}: cannot read {member.name}")
            with staging.open("wb") as out:
                shutil.copyfileobj(source, out)
    except (tarfile.TarError, OSError) as error:
        staging.unlink(missing_ok=True)
        raise SetupError(f"{tarball.name}: {error}") from error
    if (
        staging.stat().st_size != SEGMENTATION_SIZE
        or download.sha256(staging) != SEGMENTATION_SHA256
    ):
        staging.unlink(missing_ok=True)
        raise SetupError(f"{tarball.name}: {SEGMENTATION_FILE} does not match the pin")
    staging.replace(segmentation_file(directory))
    # The unpacked model is the pin from now on; the archive is 7 MB again.
    tarball.unlink(missing_ok=True)


def ensure(
    directory: Path,
    key: str,
    progress: Callable[[str], None] = print,
) -> list[str]:
    """Make both models ready. Idempotent; return what changed."""
    embedding = embedding_pin(key)
    directory.mkdir(parents=True, exist_ok=True)
    changes: list[str] = []
    unpacked = segmentation_file(directory)
    if not (unpacked.is_file() and unpacked.stat().st_size == SEGMENTATION_SIZE):
        if not download.present(directory, SEGMENTATION):
            fetch(directory, SEGMENTATION, progress)
            changes.append(f"downloaded {SEGMENTATION.name}")
        unpack(directory, progress)
        changes.append(f"unpacked {SEGMENTATION_FILE}")
    if not download.present(directory, embedding):
        fetch(directory, embedding, progress)
        changes.append(f"downloaded {embedding.name}")
    return changes
