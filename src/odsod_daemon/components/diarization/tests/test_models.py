"""The pinned models: pins, unpack, ensure, ready and the two fingerprints."""

from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from odsod_daemon.components.diarization import models
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.lib.download import Pin

PAYLOAD = b"onnx, but not really\n" * 40
EMBEDDING_BYTES = b"the embedding model\n" * 20


def archive(payload: bytes = PAYLOAD, member: str = "top/model.onnx") -> bytes:
    """A synthetic ``.tar.bz2`` shaped like the sherpa-onnx release."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:bz2") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return out.getvalue()


def synthetic(archive_bytes: bytes) -> dict[str, models.Model]:
    """Pin the synthetic files under the sample keys, for one test."""
    return {
        "synthetic-segmentation": models.Model(
            pin=Pin(
                name="synthetic.tar.bz2",
                url="http://example.invalid/synthetic.tar.bz2",
                sha256=hashlib.sha256(archive_bytes).hexdigest(),
                size=len(archive_bytes),
            ),
            file="model.onnx",
            sha256=hashlib.sha256(PAYLOAD).hexdigest(),
            size=len(PAYLOAD),
        ),
        "synthetic-embedding": models.Model(
            pin=Pin(
                name="synthetic-embedding.onnx",
                url="http://example.invalid/synthetic-embedding.onnx",
                sha256=hashlib.sha256(EMBEDDING_BYTES).hexdigest(),
                size=len(EMBEDDING_BYTES),
            ),
            file="synthetic-embedding.onnx",
            sha256=hashlib.sha256(EMBEDDING_BYTES).hexdigest(),
            size=len(EMBEDDING_BYTES),
        ),
    }


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "models" / "diarization"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch, directory: Path) -> DiarizationConfig:
    """The two synthetic pins, and a config that names them."""
    archive_bytes = archive()
    for key in ("synthetic-segmentation",):
        monkeypatch.setitem(models.SEGMENTATION, key, synthetic(archive_bytes)[key])
    for key in ("synthetic-embedding",):
        monkeypatch.setitem(models.EMBEDDING, key, synthetic(archive_bytes)[key])
    return DiarizationConfig(
        segmentation_model="synthetic-segmentation",
        embedding_model="synthetic-embedding",
    )


def test_unpack_keeps_the_model_and_drops_the_archive(directory, settings):
    directory.mkdir(parents=True)
    (directory / "synthetic.tar.bz2").write_bytes(archive())

    changes: list[str] = []
    models.unpack(directory, settings.segmentation_model, changes.append)

    assert (directory / "model.onnx").read_bytes() == PAYLOAD
    assert not (directory / "synthetic.tar.bz2").exists()
    assert changes == ["unpacking model.onnx"]


def test_unpack_refuses_a_model_that_does_not_match_the_pin(
    directory, settings, monkeypatch
):
    directory.mkdir(parents=True)
    (directory / "synthetic.tar.bz2").write_bytes(archive())
    monkeypatch.setattr(
        models,
        "SEGMENTATION",
        {
            settings.segmentation_model: models.Model(
                pin=models.segmentation_model(settings.segmentation_model).pin,
                file="model.onnx",
                sha256="0" * 64,
                size=len(PAYLOAD),
            )
        },
    )

    with pytest.raises(models.SetupError, match="does not match the pin"):
        models.unpack(directory, settings.segmentation_model, lambda text: None)
    assert not (directory / "model.onnx").exists()
    assert not list(directory.glob(".*.part"))


def test_unpack_needs_the_archive_and_its_member(directory, settings):
    with pytest.raises(models.SetupError, match="file not found"):
        models.unpack(directory, settings.segmentation_model, lambda text: None)

    directory.mkdir(parents=True)
    (directory / "synthetic.tar.bz2").write_bytes(archive(member="top/other.onnx"))
    with pytest.raises(models.SetupError, match=r"no model\.onnx"):
        models.unpack(directory, settings.segmentation_model, lambda text: None)


def test_ensure_downloads_unpacks_and_is_idempotent(directory, settings, monkeypatch):
    archive_bytes = archive()

    def fetch(directory: Path, pin: Pin, progress) -> None:
        progress(f"fetching {pin.name}")
        (directory / pin.name).write_bytes(
            archive_bytes if pin.name == "synthetic.tar.bz2" else EMBEDDING_BYTES
        )

    monkeypatch.setattr(models, "fetch", fetch)

    assert models.ready(directory, settings) is False
    changes = models.ensure(directory, settings, lambda text: None)
    assert changes == [
        "downloaded synthetic.tar.bz2",
        "unpacked model.onnx",
        "downloaded synthetic-embedding.onnx",
    ]
    assert models.ready(directory, settings) is True
    assert (directory / "model.onnx").read_bytes() == PAYLOAD
    assert (directory / "synthetic-embedding.onnx").read_bytes() == EMBEDDING_BYTES
    assert models.ensure(directory, settings, lambda text: None) == []


def test_ready_needs_both_files(directory, settings, monkeypatch):
    monkeypatch.setattr(models, "ready", models.ready)
    directory.mkdir(parents=True)
    (directory / "model.onnx").write_bytes(PAYLOAD)
    assert models.ready(directory, settings) is False
    (directory / "synthetic-embedding.onnx").write_bytes(EMBEDDING_BYTES)
    assert models.ready(directory, settings) is True


def test_an_unknown_model_key_raises():
    with pytest.raises(models.MissingModel, match="segmentation"):
        models.segmentation_model("pyannote-4")
    with pytest.raises(models.MissingModel, match="embedding"):
        models.embedding_model("whisper")


def test_setup_id_covers_the_knobs_and_embedding_id_does_not():
    base = DiarizationConfig()
    retuned = DiarizationConfig(cluster_threshold=0.7)
    assert models.setup_id(base) != models.setup_id(retuned)
    assert models.embedding_id(base) == models.embedding_id(retuned)


def test_setup_id_covers_every_knob_of_the_analysis():
    """A sweep of a chunking knob must not read another run's cache."""
    base = DiarizationConfig()
    for change in (
        DiarizationConfig(max_chunk_s=600),
        DiarizationConfig(min_sample_s=2.0),
        DiarizationConfig(chunk_link_threshold=0.5),
        DiarizationConfig(cluster_merge_threshold=None),
    ):
        assert models.setup_id(base) != models.setup_id(change)
    # The voiceprint knobs come after the analysis, so they keep its cache.
    assert models.setup_id(base) == models.setup_id(
        DiarizationConfig(voiceprint_threshold=0.7, use_signal_samples=True)
    )


def test_embedding_id_covers_the_model(monkeypatch: pytest.MonkeyPatch):
    base = DiarizationConfig()
    monkeypatch.setitem(models.EMBEDDING, "other", models.EMBEDDING["campplus"])
    other = DiarizationConfig(embedding_model="other")
    assert models.embedding_id(base) != models.embedding_id(other)
    assert models.setup_id(base) != models.setup_id(other)
    assert len(models.embedding_id(base)) == 64
    assert len(models.setup_id(base)) == 64


def test_pins_carry_the_measured_hashes():
    """The spike's table: a version bump changes these on purpose."""
    segmentation = models.SEGMENTATION["pyannote-segmentation-3.0"]
    embedding = models.EMBEDDING["campplus"]
    assert segmentation.file == "model.onnx"
    assert segmentation.size == 5_992_913
    assert segmentation.sha256.startswith("220ad67c")
    assert segmentation.pin.size == 6_958_444
    assert embedding.size == 28_281_165
    assert embedding.sha256.startswith("53cab20b")
    assert embedding.file == embedding.pin.name
