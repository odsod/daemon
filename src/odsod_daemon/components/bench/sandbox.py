"""Build a sandbox root, run speech ``--once`` and read the records back."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from odsod_daemon.components.bench import cases as bench_cases
from odsod_daemon.components.bench import setups
from odsod_daemon.components.bench.contract import (
    BenchCase,
    Outcome,
    ResultLine,
    SetupManifest,
)
from odsod_daemon.components.diarization.contract import Person
from odsod_daemon.components.interactions.contract import SPEAKER_PAD_S, at, key
from odsod_daemon.lib import audio, clock, config, documents, glossary, paths, streams

GAP_S = 5
"""Synthetic seconds between two cases (ADR-0019)."""
COMMAND_TIMEOUT_S = 900
CASE_TIMEOUT_S = 30
"""Seconds per case for one ``--once`` run; the inference host is shared."""
PROMPTS = {"ambient": "cleanup", "dictation": "cleanup-dictation"}
SPEAKING_KINDS = frozenset({"speaking", "meeting-end"})
"""The browser events that carry the `speaking` state of a meeting."""


@dataclass(frozen=True)
class RunResult:
    case: BenchCase
    outcome: Outcome
    output: str | None = None
    latency_ms: int | None = None
    error: str | None = None
    # Interaction results: the document lines, and the diarization time.
    lines: list[ResultLine] = field(default_factory=list)
    diarize_ms: int | None = None
    seconds: float | None = None


def console_script() -> str:
    """The ``odsodctl`` next to this interpreter, or one on ``PATH``."""
    candidate = Path(sys.executable).with_name("odsodctl")
    if candidate.exists():
        return str(candidate)
    found = shutil.which("odsodctl")
    if found is None:
        raise RuntimeError("odsodctl not found; install the package")
    return found


def timeout_for(cases: int) -> float:
    """The ``--once`` timeout for a sandbox with ``cases`` cases."""
    return max(COMMAND_TIMEOUT_S, cases * CASE_TIMEOUT_S)


def cache_root(roots: paths.Roots) -> Path:
    """The owner bench's saved work, next to the case directories."""
    return bench_cases.case_root(roots) / ".cache"


def diarize_cache(roots: paths.Roots) -> Path:
    """Where the child saves its analyses, so a setup skips the clustering."""
    return cache_root(roots) / "diarize"


def records_cache(roots: paths.Roots, records: str) -> Path:
    """Where one clustering's case records wait for a `people.yaml` reference."""
    return cache_root(roots) / "records" / records


CLUSTERING_KEYS = (
    "segmentation_model",
    "embedding_model",
    "min_duration_on_s",
    "min_duration_off_s",
    "cluster_threshold",
    "cluster_merge_threshold",
    "chunk_link_threshold",
    "max_chunk_s",
    "min_sample_s",
)
"""The `diarization` keys that shape a record's clusters.

`diarization.models.setup_id` hashes the same knobs for the analysis cache.
Bench may only import another component's contract, so it repeats the list;
the voiceprint and `use_signal_samples` knobs stay out, because they must not
split one clustering's records between stages.
"""


def clustering_id(roots: paths.Roots, setup: setups.Setup) -> str:
    """The record cache key of one clustering: its models and cluster knobs."""
    chosen = setups.diarization_settings(setup, roots)
    value = {name: chosen.get(name) for name in CLUSTERING_KEYS}
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def configured_setup(roots: paths.Roots, name: str) -> setups.Setup:
    """The bench setup that a `records_from` names."""
    section = config.section("bench", setups.Bench, roots=roots)
    try:
        return section.setup(name)
    except KeyError as error:
        raise ValueError(error.args[0]) from error


def records_directory(roots: paths.Roots, setup: setups.Setup) -> Path:
    """Where a setup's own runs save their records."""
    return records_cache(roots, clustering_id(roots, setup))


def records_source(roots: paths.Roots, setup: setups.Setup) -> Path:
    """Where a setup's `people.yaml` reads its referenced records from.

    A reference names a cluster of the setup that clustered the audio, so a
    later setup reads that setup's records; a replay learns as it goes and
    reads its own.
    """
    chosen = setup.diarization
    if chosen is not None and chosen.records_from is not None:
        other = configured_setup(roots, chosen.records_from)
        return records_directory(roots, other)
    return records_directory(roots, setup)


def call(
    args: list[str],
    base: Path,
    *,
    timeout_s: float = COMMAND_TIMEOUT_S,
    label: str | None = None,
    cache: Path | None = None,
) -> str | None:
    """Run ``odsodctl <args>`` in the sandbox. Error line or None."""
    name = label or args[0]
    env = {**os.environ, paths.OVERRIDE: str(base)}
    if cache is not None:
        env[paths.DIARIZE_CACHE] = str(cache)
    try:
        completed = subprocess.run(
            [console_script(), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"{name}: timed out after {timeout_s:g} s"
    if completed.returncode == 0:
        return None
    lines = [
        line.strip()
        for line in (completed.stderr or completed.stdout).splitlines()
        if line.strip()
    ]
    return lines[-1] if lines else f"{name}: exit {completed.returncode}"


def execute(
    target: str, base: Path, *, timeout_s: float = COMMAND_TIMEOUT_S
) -> str | None:
    """Run ``odsodctl run <target> --once`` in the sandbox. Error line or None."""
    return call(["run", target, "--once"], base, timeout_s=timeout_s, label=target)


def _pcm(path: Path) -> bytes:
    with wave.open(str(path)) as handle:
        return handle.readframes(handle.getnframes())


def write_pcm(state: Path, channel: str, start: datetime, pcm: bytes) -> None:
    """Write PCM into the hourly buffer at ``start``, split by hour."""
    offset = 0
    cursor = start
    while offset < len(pcm):
        hour = audio.hour_start(cursor)
        hour_offset = round((cursor - hour).total_seconds() * audio.BYTES_PER_SECOND)
        room = audio.BYTES_PER_SECOND * 3600 - hour_offset
        piece = pcm[offset : offset + room]
        path = audio.hour_file(state, channel, cursor)
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "r+b" if path.exists() else "wb"
        with path.open(mode) as handle:
            handle.seek(hour_offset)
            handle.write(piece)
        offset += len(piece)
        cursor = cursor + timedelta(seconds=len(piece) / audio.BYTES_PER_SECOND)


def _prompt_sources(setup: setups.Setup) -> dict[str, str | None]:
    if setup.kind != "pipeline":
        return {}
    cleanup = setup.cleanup
    return {
        "ambient": None if cleanup is None else cleanup.ambient_prompt,
        "dictation": None if cleanup is None else cleanup.dictation_prompt,
    }


def _write_config(
    base: Path, roots: paths.Roots, setup: setups.Setup, settings: dict[str, object]
) -> None:
    conf = setups.host_config(roots)
    common = conf.get("common")
    if not isinstance(common, dict):
        common = {}
        conf["common"] = common
    inference = common.get("inference")
    if not isinstance(inference, dict):
        inference = {}
        common["inference"] = inference
    if setup.asr is not None and setup.asr.whisper_url:
        inference["whisper_url"] = setup.asr.whisper_url
    if setup.kind == "pipeline" and setup.cleanup and setup.cleanup.llama_url:
        inference["llama_url"] = setup.cleanup.llama_url
    conf["speech"] = settings
    documents.write_json(base / "config/config.json", conf)

    found = glossary.path(roots)
    if found is not None:
        documents.write(base / "config" / found.name, found.read_bytes())

    for lane, live_name in PROMPTS.items():
        name = _prompt_sources(setup).get(lane)
        if name is None:
            source = roots.config / "prompts" / f"{live_name}.md"
        else:
            source = roots.config / "prompts" / f"{name}.md"
            if not source.exists():
                raise ValueError(f"{name}: prompt file not found")
        if source.exists():
            documents.write(
                base / "config/prompts" / f"{live_name}.md", source.read_bytes()
            )


def build(
    base: Path,
    roots: paths.Roots,
    setup: setups.Setup,
    manifest: SetupManifest,
    cases: list[BenchCase],
) -> dict[str, BenchCase]:
    """Fill a temp root. Return the synthetic ID to case map."""
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True, exist_ok=True)
    _write_config(base, roots, setup, manifest.settings)

    mapping: dict[str, BenchCase] = {}
    # A day back keeps every case in the past and inside the pending window,
    # so no case lands in tomorrow's day file near UTC midnight.
    cursor = audio.hour_start(clock.utc_now()) - timedelta(days=1)
    for case in cases:
        start = cursor
        end = start + (clock.parse_iso(case.end) - clock.parse_iso(case.start))
        directory = roots.state / "bench" / case.id
        dic = case.kind == "dictation"
        channel = "mic" if dic else str(case.channel)
        write_pcm(base / "state", channel, start, _pcm(directory / "audio.wav"))
        synthetic = f"{case.kind}-{clock.iso(start)}"
        record = {
            "ts": clock.iso(end),
            "kind": "utterance",
            "id": synthetic,
            "channel": "dic" if dic else channel,
            "start": clock.iso(start),
            "end": clock.iso(end),
        }
        directory_name = "dictation" if dic else "ambient"
        streams.append(
            streams.day_path(base / "state/utterances" / directory_name, start.date()),
            record,
        )
        mapping[synthetic] = case
        cursor = end + timedelta(seconds=GAP_S)
    return mapping


def _records(root: Path, directory: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for path in sorted(directory.glob("*.jsonl")):
        for record in streams.read_day(path):
            if "input" in record:
                found[record["input"]] = record
    return found


def _outcome(record: dict | None, error: str | None) -> tuple[Outcome, str | None]:
    if record is None:
        return "failed", error or "no record"
    value = record.get("outcome")
    if value == "ok":
        return "ok", None
    if value == "empty":
        return "empty", None
    if value == "expired":
        return "failed", "expired"
    return "failed", record.get("error") or error or "failed"


def _has_asr(base: Path) -> bool:
    return any(path.stat().st_size for path in base.glob("state/asr/*/*.jsonl"))


def read_back(
    base: Path,
    mapping: dict[str, BenchCase],
    setup: setups.Setup,
    error: str | None,
) -> list[RunResult]:
    asr: dict[str, dict] = {}
    root = base / "state/asr"
    if root.is_dir():
        for directory in sorted(root.iterdir()):
            if directory.is_dir():
                asr.update(_records(base, directory))
    text = _records(base, base / "state/text")

    results: list[RunResult] = []
    for synthetic, case in mapping.items():
        asr_record = asr.get(synthetic)
        if setup.kind == "asr":
            outcome, why = _outcome(asr_record, error)
            results.append(
                RunResult(
                    case=case,
                    outcome=outcome,
                    output=None if asr_record is None else asr_record.get("text"),
                    latency_ms=None if asr_record is None else asr_record.get("ms"),
                    error=why,
                )
            )
            continue
        text_record = text.get(synthetic)
        outcome, why = _outcome(text_record, error)
        latency = None
        if asr_record is not None and text_record is not None:
            latency = (asr_record.get("ms") or 0) + (text_record.get("ms") or 0)
        results.append(
            RunResult(
                case=case,
                outcome=outcome,
                output=None if text_record is None else text_record.get("text"),
                latency_ms=latency,
                error=why,
            )
        )
    return results


def run(
    setup: setups.Setup,
    manifest: SetupManifest,
    roots: paths.Roots,
    cases: list[BenchCase],
    *,
    isolated: bool = False,
) -> Iterator[RunResult]:
    """Run the setup over the cases in one sandbox, or one per case.

    Yield each sandbox's results as soon as it finishes.
    """
    groups = [[case] for case in cases] if isolated else [cases]
    for group in groups:
        if not group:
            continue
        base = Path(tempfile.mkdtemp(prefix="odsod-bench-"))
        try:
            mapping = build(base, roots, setup, manifest, group)
            timeout_s = timeout_for(len(group))
            error = execute("transcription", base, timeout_s=timeout_s)
            if setup.kind == "pipeline" and (error is None or _has_asr(base)):
                # Clean what transcription finished, even if it stopped early.
                cleanup_error = execute("cleanup", base, timeout_s=timeout_s)
                error = error or cleanup_error
            results = read_back(base, mapping, setup, error)
        finally:
            shutil.rmtree(base, ignore_errors=True)
        yield from results


# --- the `diarization` setup kind (ADR-0028 "Names in interactions") ---

DIARIZE_TIMEOUT_S = 1800
"""One case of diarization, models loaded from the host root."""


def interaction_id(start: datetime) -> str:
    """The interaction ID of a first utterance (ADR-0003)."""
    moment = start.astimezone(UTC)
    return moment.strftime("%Y%m%dT%H%M%S.") + f"{moment.microsecond // 1000:03d}Z"


def diarized_channel(directory: Path) -> str:
    """A recorder case has `mic` only and diarizes it; a desktop case `sys`."""
    return "mic" if not (directory / "sys.wav").exists() else "sys"


def case_lines(roots: paths.Roots, case: BenchCase) -> list[dict[str, Any]]:
    """The document lines of an interaction case: `{id, start, end, ...}`."""
    path = bench_cases.case_dir(roots, case.id) / "lines.json"
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    lines = value.get("lines") if isinstance(value, dict) else value
    return [line for line in lines or [] if isinstance(line, dict)]


def masked_lines(roots: paths.Roots, case: BenchCase, mask: str) -> set[str]:
    """The reference line ids a mask hides; every id for `all`.

    The two folds split the case's sorted reference ids between them, so one
    pair of runs covers every line exactly once.
    """
    if mask == "none":
        return set()
    ids = sorted(bench_cases.reference_speakers(roots, case))
    if mask == "all":
        return set(ids)
    fold = 0 if mask == "fold-1" else 1
    return {line_id for index, line_id in enumerate(ids) if index % 2 == fold}


def mask_signals(
    signals: list[dict[str, Any]],
    spans: list[tuple[datetime, datetime]],
    pad_s: float,
) -> list[dict[str, Any]]:
    """Clear the browser's `speaking` state over each masked line.

    A line meets the browser's signal padded, so each span is padded by the
    same window, and overlapping spans merge. Inside a merged span the
    meeting's own `speaking` events are dropped; an empty `names` event starts
    it and the state in force at its end comes back, so the lines around keep
    their name.
    """
    merged = _merge(
        [
            (begin - timedelta(seconds=pad_s), end + timedelta(seconds=pad_s))
            for begin, end in spans
        ]
    )
    if not merged:
        return signals
    keys = {
        key(item)
        for item in signals
        if item.get("kind") in SPEAKING_KINDS and item.get("platform")
    }
    kept = list(signals)
    added: list[dict[str, Any]] = []
    for meeting in sorted(keys, key=lambda item: item or ("", "")):
        group = [
            item
            for item in signals
            if item.get("kind") in SPEAKING_KINDS and key(item) == meeting
        ]
        template = next(
            (item for item in group if item.get("kind") == "speaking"), None
        )
        if template is None:
            continue
        for begin, end in merged:
            kept = [
                item
                for item in kept
                if not (
                    item.get("kind") == "speaking"
                    and key(item) == meeting
                    and begin <= at(item) <= end
                )
            ]
            added.append(_speaking(begin, [], template))
            names = _state(group, end)
            if names:
                added.append(_speaking(end, names, template))
    return [*kept, *added]


def _merge(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Overlapping and touching spans as one."""
    merged: list[tuple[datetime, datetime]] = []
    for begin, end in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


def _state(group: list[dict[str, Any]], moment: datetime) -> list[str]:
    """The `speaking` names in force at ``moment``; a meeting end clears them."""
    names: list[str] = []
    for event in sorted(group, key=at):
        if at(event) > moment:
            break
        if event.get("kind") == "meeting-end":
            names = []
        else:
            names = list(event.get("names") or [])
    return names


def _speaking(
    moment: datetime, names: list[str], template: dict[str, Any]
) -> dict[str, Any]:
    """A `speaking` event of the same meeting as ``template``."""
    return {
        "ts": clock.iso(moment),
        "at": clock.iso(moment),
        "kind": "speaking",
        "platform": template.get("platform"),
        "code": template.get("code"),
        "names": list(names),
    }


def people_without_case(entries: list[Person], case: BenchCase) -> list[Person]:
    """Drop the case's own `people.yaml` references (leave-one-out)."""
    kept = []
    for person in entries:
        voices = [
            voice
            for voice in person.voices
            if not (voice.host == case.host and voice.interaction == case.source_id)
        ]
        kept.append(person.model_copy(update={"voices": voices}))
    return kept


def voices_without_case(
    records: list[dict[str, Any]], case: BenchCase
) -> list[dict[str, Any]]:
    """Drop the `voices/` samples that overlap the case's own range."""
    begin, end = clock.parse_iso(case.start), clock.parse_iso(case.end)
    kept = []
    for record in records:
        try:
            start, stop = (
                clock.parse_iso(record["start"]),
                clock.parse_iso(record["end"]),
            )
        except KeyError, ValueError:
            kept.append(record)
            continue
        if start < end and stop > begin:
            continue
        kept.append(record)
    return kept


def _people_yaml(path: Path) -> list[Person]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []
    return [Person.model_validate(item) for item in raw]


def _host_people(roots: paths.Roots) -> list[Person]:
    path = roots.config / "people.yaml"
    return [] if not path.exists() else _people_yaml(path)


def setup_people(roots: paths.Roots, setup: setups.Setup) -> list[Person]:
    """The setup's own `people.yaml`, or the host's."""
    chosen = setup.diarization
    if chosen is None or chosen.people_file is None:
        return _host_people(roots)
    path = Path(chosen.people_file)
    if not path.is_file():
        raise ValueError(f"{path}: people.yaml not found")
    return _people_yaml(path)


def _record_target(base: Path, case: BenchCase, host: str) -> Path:
    """Where the sandbox keeps the `diarization/` records of ``host``."""
    if host == case.host:
        return base / "state/diarization"
    return base / "state/hosts" / paths.check_host(host) / "diarization"


def _write_diarization_records(
    base: Path,
    roots: paths.Roots,
    setup: setups.Setup,
    case: BenchCase,
    entries: list[Person],
    *,
    records: Path | None = None,
) -> None:
    """Copy the `diarization/` records the references point at.

    The case's own record stays out (leave-one-out), so nothing matches its
    own recording. A setup with its own `people.yaml` reads one clustering's
    saved records, so its references name the clusters that clustering
    produced; a replay passes its own directory in ``records``.
    """
    wanted = {
        (voice.host, voice.interaction) for person in entries for voice in person.voices
    }
    if not wanted:
        return
    chosen = setup.diarization
    if chosen is not None and chosen.people_file is not None:
        source = records if records is not None else records_source(roots, setup)
        _copy_cached_records(base, roots, case, source, wanted)
        return
    for host, root in _host_roots(roots):
        directory = root.state / "diarization"
        if not directory.is_dir():
            continue
        wanted_here = {interaction for name, interaction in wanted if name == host}
        if not wanted_here:
            continue
        target = _record_target(base, case, host)
        for path in sorted(directory.glob("*.jsonl")):
            found = [
                record
                for record in streams.read_day(path)
                if record.get("input") in wanted_here
                and record.get("outcome") == "ok"
                and not (host == case.host and record.get("input") == case.source_id)
            ]
            if not found:
                continue
            documents.write(
                target / path.name,
                "".join(
                    json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for record in found
                ),
            )


def _copy_cached_records(
    base: Path,
    roots: paths.Roots,
    case: BenchCase,
    source: Path,
    wanted: set[tuple[str, str]],
) -> None:
    """One clustering's saved records of the earlier cases, minus this one.

    A reference that has no record fails the case: a silent zero would score
    as a clean run with no voiceprints at all.
    """
    if not source.is_dir():
        raise ValueError(
            f"{source}: no saved records; run the setup that clustered them"
        )
    hosts = {item.id: item.host for item in bench_cases.load_cases(roots)}
    found: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for path in sorted(source.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        ident = str(record.get("input"))
        host = hosts.get(path.stem, case.host)
        if record.get("outcome") != "ok":
            continue
        seen.add((host, ident))
        if (host, ident) not in wanted:
            continue
        if host == case.host and ident == case.source_id:
            continue
        found.setdefault(host, []).append(record)
    missing = sorted(
        f"{host}/{ident}"
        for host, ident in wanted
        if (host, ident) not in seen
        and not (host == case.host and ident == case.source_id)
    )
    if missing:
        raise ValueError(f"{source}: no record for {', '.join(missing)}")
    for host, records in found.items():
        documents.write(
            _record_target(base, case, host) / f"{clock.utc_now().date()}.jsonl",
            "".join(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                for record in records
            ),
        )


def save_case_record(directory: Path, case: BenchCase, record: dict[str, Any]) -> None:
    """Save the case's record under its source id, for a `people.yaml` ref."""
    if record.get("outcome") != "ok":
        return
    documents.write_json(
        directory / f"{case.id}.json", {**record, "input": case.source_id}
    )


def _host_roots(roots: paths.Roots) -> list[tuple[str, paths.Roots]]:
    """This root, then every satellite host root on the base (ADR-0024)."""
    return bench_cases.host_roots(roots)


def _host_voices(roots: paths.Roots) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    directory = roots.state / "voices"
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.jsonl")):
        found[path.name] = streams.read_day(path)
    return found


def _write_diarization_config(
    base: Path,
    roots: paths.Roots,
    setup: setups.Setup,
    case: BenchCase,
    *,
    records: Path | None = None,
) -> None:
    conf = setups.host_config(roots)
    common = conf.get("common")
    if not isinstance(common, dict):
        common = {}
        conf["common"] = common
    # The case's host is the one the record and the references name.
    common["host"] = case.host
    conf["diarization"] = {
        **setups.diarization_settings(setup, roots),
        "enabled": True,
    }
    conf["interactions"] = setups.interaction_settings(setup, roots)
    documents.write_json(base / "config/config.json", conf)

    entries = people_without_case(setup_people(roots, setup), case)
    if entries:
        documents.write(
            base / "config/people.yaml",
            yaml.safe_dump(
                [person.model_dump(mode="json") for person in entries],
                allow_unicode=True,
                sort_keys=False,
            ),
        )
    chosen = setup.diarization
    if chosen is None or chosen.people_file is None:
        # A setup with its own people file enrols only what it is given; the
        # live samples would name voices the calibration did not choose.
        for name, samples in _host_voices(roots).items():
            kept = voices_without_case(samples, case)
            if not kept:
                continue
            documents.write(
                base / "state/voices" / name,
                "".join(
                    json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for record in kept
                ),
            )
    _write_diarization_records(base, roots, setup, case, entries, records=records)
    models = roots.state / "models"
    if models.is_dir():
        (base / "state").mkdir(parents=True, exist_ok=True)
        (base / "state/models").symlink_to(models, target_is_directory=True)


def _write_diarization_audio(
    base: Path,
    directory: Path,
    case: BenchCase,
    channel: str,
    start: datetime,
) -> datetime:
    """Write the case audio at its synthetic time. Return its end."""
    write_pcm(base / "state", channel, start, _pcm(directory / f"{channel}.wav"))
    return start + (clock.parse_iso(case.end) - clock.parse_iso(case.start))


def _shift(record: dict[str, Any], delta: timedelta) -> dict[str, Any]:
    """Move a signal record to the case's synthetic time."""
    value = dict(record)
    for name in ("at", "ts"):
        text = value.get(name)
        if not isinstance(text, str):
            continue
        try:
            value[name] = clock.iso(clock.parse_iso(text) + delta)
        except ValueError:
            continue
    return value


def _write_diarization_speech(
    base: Path,
    directory: Path,
    roots: paths.Roots,
    case: BenchCase,
    channel: str,
    start: datetime,
    lines: list[dict[str, Any]],
    mask: str,
    pad_s: float,
) -> None:
    """Write the case's speech, coverage and browser signals.

    Called after `diarize run`, so its harvest step never sees the case's own
    lines and cannot match the case against itself.
    """
    origin = clock.parse_iso(case.start)
    delta = start - origin
    end = start + (clock.parse_iso(case.end) - origin)
    hidden = masked_lines(roots, case, mask)
    spans = [
        (
            start + (clock.parse_iso(line["start"]) - origin),
            start + (clock.parse_iso(line["end"]) - origin),
        )
        for line in lines
        if line["id"] in hidden
    ]
    for line in lines:
        at = start + (clock.parse_iso(line["start"]) - origin)
        stop = at + (clock.parse_iso(line["end"]) - clock.parse_iso(line["start"]))
        record = {
            "ts": clock.iso(stop),
            "kind": "utterance",
            "id": line["id"],
            "channel": line.get("channel") or channel,
            "start": clock.iso(at),
            "end": clock.iso(stop),
        }
        streams.append(
            streams.day_path(base / "state/utterances/ambient", at.date()), record
        )
        streams.append(
            streams.day_path(base / "state/text", at.date()),
            {
                **record,
                "kind": "text",
                "input": line["id"],
                "outcome": "ok",
                "text": str(line.get("text") or "Hej"),
                "language": case.language or "sv",
                "raw": False,
                "setup": "bench",
                "ms": 10,
            },
        )
    path = directory / "signals.json"
    found: Any = []
    if path.exists():
        value = json.loads(path.read_text(encoding="utf-8"))
        found = value.get("signals") if isinstance(value, dict) else value
    signals: list[Any] = found if isinstance(found, list) else []
    moved: list[dict[str, Any]] = []
    for signal in signals or []:
        if not isinstance(signal, dict):
            continue
        shifted = _shift(signal, delta)
        moment = shifted.get("at") or shifted.get("ts")
        if not isinstance(moment, str):
            continue
        moved.append(shifted)
    if mask == "all":
        moved = [signal for signal in moved if signal.get("kind") != "speaking"]
    elif spans:
        moved = mask_signals(moved, spans, pad_s)
    for signal in moved:
        moment = signal.get("at") or signal.get("ts")
        if not isinstance(moment, str):
            continue
        streams.append(
            streams.day_path(
                base / "state/events/signals", clock.parse_iso(moment).date()
            ),
            signal,
        )
    # Coverage past the cutoff closes the trailing interaction (ADR-0016).
    coverage_end = end + timedelta(hours=2)
    for name in audio.channels(base / "state"):
        streams.append(
            streams.day_path(base / "state/coverage", coverage_end.date()),
            {
                "ts": clock.iso(coverage_end),
                "kind": "covered",
                "channel": name,
                "end": clock.iso(coverage_end),
            },
        )


def _newest_record(base: Path, ident: str, channel: str) -> dict[str, Any] | None:
    found = None
    directory = base / "state/diarization"
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.jsonl")):
        for record in streams.read_day(path):
            if record.get("input") != ident or record.get("channel") != channel:
                continue
            found = record
    return found


def _written_lines(base: Path) -> dict[str, tuple[str, str | None]]:
    """The produced document's lines: id -> (name, cluster)."""
    found: dict[str, tuple[str, str | None]] = {}
    directory = base / "state/documents/interactions"
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.md")):
        for line in bench_cases.parse_document(path.read_text(encoding="utf-8")):
            found[line.id] = (line.name, line.cluster)
    return found


def run_diarization(
    setup: setups.Setup,
    manifest: SetupManifest,
    roots: paths.Roots,
    case: BenchCase,
    *,
    records: Path | None = None,
) -> RunResult:
    """Run `diarize run` and `interactions --once` for one interaction case.

    One sandbox per case: the case's own references, records and voice
    samples are left out, so nothing matches its own recording (ADR-0028).
    ``records`` overrides both the directory a people file reads and the one
    the run saves into (the replay keeps its own there).
    """
    directory_of = records if records is not None else records_directory(roots, setup)
    directory = bench_cases.case_dir(roots, case.id)
    lines = case_lines(roots, case)
    # `diarize run` processes the whole interaction range (benchmarking PRD).
    seconds = (clock.parse_iso(case.end) - clock.parse_iso(case.start)).total_seconds()
    if not lines:
        return RunResult(case=case, outcome="failed", error="no lines.json")
    channel = diarized_channel(directory)
    base = Path(tempfile.mkdtemp(prefix="odsod-bench-"))
    try:
        for name in ("state", "run", "config"):
            (base / name).mkdir(parents=True, exist_ok=True)
        if channel == "mic":
            # A recorder root hears the mic only (ADR-0028).
            (base / "state/events/recorder").mkdir(parents=True, exist_ok=True)
        try:
            _write_diarization_config(base, roots, setup, case, records=records)
        except ValueError as error:
            # A missing people file or record must fail this case, not the run.
            return RunResult(
                case=case, outcome="failed", error=str(error), seconds=seconds
            )
        start = audio.hour_start(clock.utc_now()) - timedelta(days=1)
        end = _write_diarization_audio(base, directory, case, channel, start)
        # The interaction ID is the first utterance's start (ADR-0003), which
        # is not the case start when the range opens with silence.
        first = start + (
            clock.parse_iso(lines[0]["start"]) - clock.parse_iso(case.start)
        )
        ident = interaction_id(first)
        interactions = setups.interaction_settings(setup, roots)
        argv = [
            "diarize",
            "run",
            "--host",
            case.host,
            "--id",
            ident,
            "--channel",
            channel,
            "--start",
            clock.iso(start),
            "--end",
            clock.iso(end),
            "--owner",
            str(interactions.get("owner_name") or "Owner"),
        ]
        for alias in interactions.get("owner_aliases") or []:
            argv += ["--owner-alias", str(alias)]
        error = call(
            argv,
            base,
            timeout_s=DIARIZE_TIMEOUT_S,
            label="diarize",
            cache=diarize_cache(roots),
        )
        mask = "none" if setup.diarization is None else setup.diarization.mask
        pad = interactions.get("speaker_pad_s")
        pad_s = SPEAKER_PAD_S if pad is None else float(pad)
        if error is None:
            _write_diarization_speech(
                base, directory, roots, case, channel, start, lines, mask, pad_s
            )
            error = call(
                ["run", "interactions", "--once"],
                base,
                timeout_s=timeout_s_for_one(seconds),
                label="interactions",
            )
        record = _newest_record(base, ident, channel)
        produced = _written_lines(base)
        if record is None or record.get("outcome") != "ok" or not produced:
            reason = error
            if reason is None:
                reason = "no diarization record" if record is None else "no document"
            return RunResult(case=case, outcome="failed", error=reason, seconds=seconds)
        save_case_record(directory_of, case, record)
        hidden = masked_lines(roots, case, mask)
        result_lines = []
        for line in lines:
            found = produced.get(line["id"])
            if found is None:
                continue
            result_lines.append(
                ResultLine(
                    id=line["id"],
                    seconds=round(
                        (
                            clock.parse_iso(line["end"])
                            - clock.parse_iso(line["start"])
                        ).total_seconds(),
                        3,
                    ),
                    name=found[0],
                    cluster=found[1],
                    masked=line["id"] in hidden,
                )
            )
        return RunResult(
            case=case,
            outcome="ok",
            output="\n".join(f"{line.name}: {line.id}" for line in result_lines),
            lines=result_lines,
            diarize_ms=record.get("ms"),
            seconds=round(seconds, 3),
        )
    finally:
        shutil.rmtree(base, ignore_errors=True)


def timeout_s_for_one(seconds: float) -> float:
    """The `interactions --once` timeout for one case of ``seconds`` audio."""
    return max(COMMAND_TIMEOUT_S, seconds * 10)
