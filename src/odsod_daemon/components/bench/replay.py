"""Replay interaction cases in time order, learning names as the vault would.

The owner bench calibrates `interactions.speaker_precedence` and the
voiceprint settings by replaying the cases: a finished case teaches the next
one the clusters that are clearly one person, the way the vault ingest writes
`people.yaml` (ADR-0028).
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from odsod_daemon.components.bench import cases as bench_cases
from odsod_daemon.components.bench import sandbox, setups
from odsod_daemon.components.bench.contract import BenchCase
from odsod_daemon.components.diarization.contract import Person, VoiceRef
from odsod_daemon.lib import clock, paths

LEARN_SHARE = 0.8
"""The share of a cluster's reference time that one name must hold."""
LEARN_S = 10.0
"""The reference time a cluster needs before the vault names it."""


class Step(BaseModel):
    """What one replay step named, as shares of the case's reference time."""

    case: str
    outcome: str
    named: float
    correct: float
    false_name: float
    error: str | None = None


class Replay(BaseModel):
    setup: str
    steps: list[Step] = Field(default_factory=list)


@dataclass(frozen=True)
class Learned:
    """One cluster of a finished case that carries one person's name."""

    host: str
    source_id: str
    cluster: str
    name: str


def learned(
    case: BenchCase, result: sandbox.RunResult, truth: dict[str, str]
) -> list[Learned]:
    """The clusters of a finished case that the vault would name."""
    totals: dict[str, dict[str, float]] = {}
    for line in result.lines:
        name = truth.get(line.id)
        if name is None or line.cluster is None:
            continue
        by_name = totals.setdefault(line.cluster, {})
        by_name[name] = by_name.get(name, 0.0) + line.seconds
    found: list[Learned] = []
    for cluster in sorted(totals):
        by_name = totals[cluster]
        total = sum(by_name.values())
        name = max(by_name, key=lambda key: by_name[key])
        if total < LEARN_S or by_name[name] / total < LEARN_SHARE:
            continue
        found.append(Learned(case.host, case.source_id, cluster, name))
    return found


def people(found: list[Learned]) -> list[Person]:
    """The `people.yaml` of the earlier cases: one entry per name."""
    voices: dict[str, list[VoiceRef]] = {}
    for item in found:
        voices.setdefault(item.name, []).append(
            VoiceRef(host=item.host, interaction=item.source_id, cluster=item.cluster)
        )
    return [Person(name=name, voices=voices[name]) for name in sorted(voices)]


def write_people(path: Path, entries: list[Person]) -> None:
    """Write the temp `people.yaml` the setup's sandbox reads."""
    path.write_text(
        yaml.safe_dump(
            [person.model_dump(mode="json") for person in entries],
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def step(
    roots: paths.Roots,
    case: BenchCase,
    result: sandbox.RunResult,
    truth: dict[str, str],
    known: set[str],
) -> Step:
    """The shares of the case's reference time: named, right and falsely named."""
    seconds: dict[str, float] = {}
    for line in sandbox.case_lines(roots, case):
        if line["id"] not in truth:
            continue
        seconds[line["id"]] = (
            clock.parse_iso(line["end"]) - clock.parse_iso(line["start"])
        ).total_seconds()
    total = sum(seconds.values())
    produced = {line.id: line.name for line in result.lines}

    def share(seconds_sum: float) -> float:
        return 0.0 if total <= 0 else round(100 * seconds_sum / total, 2)

    named = sum(
        value for ident, value in seconds.items() if produced.get(ident) in known
    )
    correct = sum(
        value for ident, value in seconds.items() if produced.get(ident) == truth[ident]
    )
    false = sum(
        value
        for ident, value in seconds.items()
        if produced.get(ident) in known and produced.get(ident) != truth[ident]
    )
    return Step(
        case=case.id,
        outcome=result.outcome,
        named=share(named),
        correct=share(correct),
        false_name=share(false),
        error=result.error,
    )


def run(roots: paths.Roots, setup: setups.Setup) -> Replay:
    """Run the setup's interaction cases oldest first, learning as it goes."""
    chosen = [
        case
        for case in sorted(bench_cases.load_cases(roots), key=lambda item: item.start)
        if case.kind == "interaction" and bench_cases.reference(roots, case) is not None
    ]
    chosen_setup = setup.diarization
    if chosen_setup is None:
        raise ValueError("a replay needs a diarization setup")
    manifest = setups.manifest(setup, roots)
    report = Replay(setup=setup.name)
    found: list[Learned] = []
    with tempfile.TemporaryDirectory(prefix="odsod-bench-replay-") as directory:
        path = Path(directory) / "people.yaml"
        for case in chosen:
            write_people(path, people(found))
            current = setup.model_copy(
                update={
                    "diarization": chosen_setup.model_copy(
                        update={"people_file": str(path)}
                    )
                }
            )
            result = sandbox.run_diarization(current, manifest, roots, case)
            truth = bench_cases.reference_speakers(roots, case)
            report.steps.append(
                step(roots, case, result, truth, {item.name for item in found})
            )
            found += learned(case, result, truth)
    return report


def render(result: Replay) -> str:
    return "\n".join(
        f"{step.case} {step.outcome} named {step.named:g}% "
        f"correct {step.correct:g}% false-name {step.false_name:g}%"
        + (f" {step.error}" if step.error else "")
        for step in result.steps
    )
