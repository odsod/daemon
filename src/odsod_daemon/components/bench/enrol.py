"""Suggest `people.yaml` voice references from meetings the browser named.

The owner chooses who gets a voiceprint (ADR-0028). For those people, this
finds the diarized clusters whose `sys` lines the browser names clearly, and
checks each cluster against the person's other voices. The owner then adds
the clear ones and drops listed ones that no longer agree. It writes nothing.

A line's cluster is the `spk:` tag of the published document, so a meeting
counts once the live diarization record is in its document.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable
from datetime import timedelta
from typing import Literal

import numpy as np
import yaml
from pydantic import BaseModel, Field

from odsod_daemon.components.bench import cases, sandbox, setups
from odsod_daemon.components.bench.replay import LEARN_S, LEARN_SHARE
from odsod_daemon.components.diarization.contract import Person
from odsod_daemon.lib import clock, paths, streams

AGREE = 0.8
"""The cosine a voice needs to the person's other voices: the print gate."""
LEAD = 0.2
"""How far it must lead the next person's voices."""
SHOW_S = 3.0
"""The browser time a cluster needs before it shows as a candidate."""

Verdict = Literal["add", "keep", "drop", "wait", "missing"]
Key = tuple[str, str, str]


class Voice(BaseModel):
    """One cluster of one person: listed in `people.yaml`, or a candidate."""

    name: str
    host: str
    interaction: str
    cluster: str
    listed: bool
    # Confident browser time on the cluster, and the share this name holds.
    reference_s: float = 0.0
    share: float = 0.0
    own: float | None = None
    next_name: str | None = None
    next_score: float | None = None
    verdict: Verdict


class Suggestions(BaseModel):
    voices: list[Voice] = Field(default_factory=list)


def _unit(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    return vector if norm == 0 else vector / norm


def _records(roots: paths.Roots) -> dict[tuple[str, str], dict]:
    """The last `ok` sys diarization record of each (host, interaction)."""
    found: dict[tuple[str, str], dict] = {}
    for host, source in cases.host_roots(roots):
        directory = source.state / "diarization"
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.jsonl")):
            for record in streams.read_day(path):
                if record.get("outcome") == "ok" and record.get("channel") == "sys":
                    found[(host, str(record.get("input")))] = record
    return found


def _vectors(records: dict[tuple[str, str], dict]) -> dict[Key, np.ndarray]:
    """Each cluster centroid of the newest embedding setup."""
    newest = max(records.values(), key=lambda record: record["ts"], default=None)
    setup = None if newest is None else newest.get("embedding_setup")
    found: dict[Key, np.ndarray] = {}
    for (host, interaction), record in records.items():
        if record.get("embedding_setup") != setup:
            continue
        for cluster, info in (record.get("clusters") or {}).items():
            text = info.get("embedding_b64")
            if text:
                vector = np.frombuffer(base64.b64decode(text), dtype=np.float32)
                found[(host, interaction, cluster)] = _unit(vector)
    return found


def _names(entries: Iterable[Person]) -> dict[str, str]:
    """Each name and alias the browser may show, to the person's name."""
    found: dict[str, str] = {}
    for person in entries:
        for name in [person.name, *person.aliases]:
            found[name.casefold()] = person.name
    return found


def browser_clusters(roots: paths.Roots, days: int) -> dict[Key, dict[str, float]]:
    """Confident browser seconds per name on each cluster of recent meetings."""
    owner = cases.InteractionsPeek.model_validate(
        setups.host_section(roots, "interactions")
    )
    now = clock.utc_now()
    totals: dict[Key, dict[str, float]] = {}
    for host, source in cases.host_roots(roots):
        latest: dict[str, dict] = {}
        for record in streams.read_days(
            source.state / "interactions",
            (now - timedelta(days=days)).date(),
            now.date(),
        ):
            if record.get("outcome") == "ok" and isinstance(
                record.get("meeting"), dict
            ):
                latest[str(record["id"])] = record
        for record in latest.values():
            candidate = cases.interaction_candidate(host, source, record)
            assert candidate.meeting is not None
            lines = cases.interaction_lines(source, candidate)
            signals = cases.interaction_signals(source, candidate)
            clusters = {line["id"]: line.get("cluster") for line in lines}
            for line in cases.cdp_coverage(lines, signals, candidate.meeting, owner):
                cluster = clusters.get(line["id"])
                if not line["confident"] or not cluster:
                    continue
                by_name = totals.setdefault((host, candidate.source_id, cluster), {})
                by_name[line["name"]] = by_name.get(line["name"], 0.0) + line["seconds"]
    return totals


def suggest(roots: paths.Roots, days: int = 14) -> Suggestions:
    """The listed voices and the candidates of each person, with verdicts."""
    entries = sandbox.host_people(roots)
    people = _names(entries)
    vectors = _vectors(_records(roots))
    voices: dict[Key, Voice] = {}
    for person in entries:
        for ref in person.voices:
            key = (ref.host, ref.interaction, ref.cluster)
            voices[key] = Voice(
                name=person.name,
                host=ref.host,
                interaction=ref.interaction,
                cluster=ref.cluster,
                listed=True,
                verdict="keep" if key in vectors else "missing",
            )
    for key, by_name in browser_clusters(roots, days).items():
        top = max(by_name, key=lambda name: by_name[name])
        total = sum(by_name.values())
        person = people.get(top.casefold())
        if (
            person is None
            or by_name[top] < SHOW_S
            or by_name[top] / total < LEARN_SHARE
        ):
            continue
        voice = voices.get(key) or Voice(
            name=person,
            host=key[0],
            interaction=key[1],
            cluster=key[2],
            listed=False,
            verdict="wait",
        )
        voice.reference_s = round(total, 1)
        voice.share = round(by_name[top] / total, 2)
        voices[key] = voice
    _judge(voices, vectors)
    ordered = sorted(
        voices.values(),
        key=lambda voice: (voice.name, voice.interaction, voice.cluster),
    )
    return Suggestions(voices=ordered)


def _clear(voice: Voice) -> bool:
    return voice.reference_s >= LEARN_S and voice.share >= LEARN_SHARE


def _judge(voices: dict[Key, Voice], vectors: dict[Key, np.ndarray]) -> None:
    """Score each voice against the person's other voices and the others'."""
    basis: dict[str, dict[Key, np.ndarray]] = {}
    for key, voice in voices.items():
        if key in vectors and (voice.listed or _clear(voice)):
            basis.setdefault(voice.name, {})[key] = vectors[key]
    for key, voice in voices.items():
        if key not in vectors:
            continue
        own = [
            vector
            for other, vector in basis.get(voice.name, {}).items()
            if other != key
        ]
        if own:
            voice.own = round(float(vectors[key] @ _unit(np.sum(own, axis=0))), 2)
            rivals = [
                (
                    float(vectors[key] @ _unit(np.sum(list(found.values()), axis=0))),
                    name,
                )
                for name, found in basis.items()
                if name != voice.name
            ]
            if rivals:
                score, name = max(rivals)
                voice.next_name, voice.next_score = name, round(score, 2)
        rival = -1.0 if voice.next_score is None else voice.next_score
        agrees = (
            voice.own is not None and voice.own >= AGREE and voice.own - rival >= LEAD
        )
        if voice.listed:
            voice.verdict = "drop" if voice.own is not None and not agrees else "keep"
        else:
            voice.verdict = "add" if agrees and _clear(voice) else "wait"


def render(result: Suggestions) -> str:
    """The changes per person, the kept count, and the YAML to add."""
    if not result.voices:
        return "no listed voices or candidates"
    lines: list[str] = []
    for name in sorted({voice.name for voice in result.voices}):
        mine = [voice for voice in result.voices if voice.name == name]
        kept = sum(voice.verdict == "keep" for voice in mine)
        lines.append(f"{name}: keep {kept}")
        for voice in mine:
            if voice.verdict == "keep":
                continue
            own = "-" if voice.own is None else f"{voice.own:.2f}"
            rival = (
                ""
                if voice.next_name is None
                else f", next {voice.next_name} {voice.next_score:.2f}"
            )
            where = f"{voice.host} {voice.interaction} {voice.cluster}"
            evidence = f"{voice.reference_s:.0f} s at {100 * voice.share:.0f}%"
            lines.append(f"  {voice.verdict:7} {where}: {evidence}, own {own}{rival}")
    added: dict[str, list[dict[str, str]]] = {}
    for voice in result.voices:
        if voice.verdict == "add":
            added.setdefault(voice.name, []).append(
                {
                    "host": voice.host,
                    "interaction": voice.interaction,
                    "cluster": voice.cluster,
                }
            )
    if added:
        lines += ["", "voices to add to people.yaml:"]
        lines.append(
            yaml.safe_dump(added, allow_unicode=True, sort_keys=False).rstrip()
        )
    return "\n".join(lines)
