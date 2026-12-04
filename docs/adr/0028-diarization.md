# ADR-0028: Speaker diarization and voiceprints

## Status

Accepted. Supersedes the "diarization deferred" notes in
[ADR-0002](0002-high-level-architecture.md),
[ADR-0005](0005-components-and-implementation.md) and
[ADR-0006](0006-installation.md).

## Date

2026-12-03

## Context

- Interaction documents name meeting speakers from the browser's speaking
  indicator ([ADR-0014](0014-signals.md), [ADR-0016](0016-interactions.md)).
  Outside meetings, desktop `sys` lines are "Others" and portable recorder
  `mic` lines are "Room" ([ADR-0026](0026-portable-recorder.md)).
- ADR-0002 and ADR-0005 deferred diarization because `pyannote.audio`
  brought `torch`, a Hugging Face token and heavy CPU load.
- `sherpa-onnx` runs pyannote segmentation-3.0 and ONNX speaker embedding
  models on CPU through `onnxruntime`, with no `torch` and no Hugging Face
  token.
- The brain vault's ingest agent already reads every interaction document
  and fixes terms in `config/glossary.yaml` ([ADR-0021](0021-glossary.md)).
  The same loop can feed speaker fixes back into future recordings without
  requiring the owner to enroll voices by hand.
- Biometric voice embeddings are sensitive. They must stay in daemon state
  on the owner's hosts, out of the synced vault and its git history.
- Owner decisions (2026-12-03):
  - Run diarization as a child process per interaction, not a resident
    service.
  - Keep embeddings in daemon state; the vault holds names and references
    only.
  - Ship `sherpa-onnx` in the `diarize` extra (reserved in
    [ADR-0009](0009-taxonomy-and-code-organization.md)); the `machine` repo
    installs it on the base.
  - Harvest owner prints from dictation (`dic`). Store signal samples from
    the start, but keep them off for matching until bench confirms they are
    clean.
  - `interactions.speaker_precedence` is `cluster_vote`, picked by the
    calibration bench.
  - Choose the embedding model and tuned thresholds from the spike
    investigation (`docs/investigation/`) and bench.

## Decision

### Purpose

- Split voices in an interaction into stable clusters (`Speaker 1`,
  `Speaker 2`, …) and name known speakers from voiceprints.
- Feed speaker fixes made in the brain vault back into future recordings
  across all host roots on the base.
- PRDs: [interactions](../prd/interactions.md) (AC-3, AC-4, AC-22 to
  AC-24), [benchmarking](../prd/benchmarking.md) (speaker measures).

### Components

| Component     | Service or command                                      | Job                                                              |
| ------------- | ------------------------------------------------------- | ---------------------------------------------------------------- |
| `diarization` | `odsodctl diarize setup`, `odsodctl diarize run`        | Download pinned models; harvest voice samples; diarize and match |
| `diarization` | `odsodctl voices list`, `odsodctl voices forget <name>` | Inspect and delete stored voiceprint samples                     |

- No new systemd service and no trigger stream.
- Interactions starts `odsodctl diarize run --host <h> --id <id> --channel
  <mic|sys> --start <iso> --end <iso>` as an async child process when an
  interaction closes and is not skipped ([ADR-0016](0016-interactions.md)).
- The child process keeps CPU work and the GIL out of `pipeline`
  ([ADR-0027](0027-speech-service.md)), uses no idle RAM, and exits when
  done.

### Writes

| Path                                      | Kind   | Records and fields                                                         |
| ----------------------------------------- | ------ | -------------------------------------------------------------------------- |
| `state/hosts/<h>/diarization/<day>.jsonl` | Stream | `diarization` records for host `<h>` (or `state/diarization/` on one root) |
| `state/voices/<day>.jsonl`                | Stream | `sample` records, in the base's own state root (not per host root)         |
| `state/models/diarization/`               | Files  | Pinned ONNX models, written by `odsodctl diarize setup`                    |

#### `diarization/` record

| Field                     | Seam | Meaning                                                         |
| ------------------------- | ---- | --------------------------------------------------------------- |
| `kind`, `ts`, `input`     | yes  | `diarization`; interaction ID                                   |
| `outcome`                 | yes  | `ok`, `empty` (silence), `expired` (audio gone), `failed`       |
| `channel`, `start`, `end` | yes  | Diarized channel (`mic` or `sys`) and interaction range         |
| `segments`                | yes  | `{start_s, end_s, cluster}` offsets from `start`                |
| `clusters`                | yes  | `c0 -> {label, name, score, source, duration_s, embedding_b64}` |
| `setup`, `ms`, `error`    | yes  | Model and settings fingerprint, time in ms, one-line error      |

- Each cluster stores its centroid as L2-normalized float32 in
  `embedding_b64` (about 1.4 KB each).
- `diarization/` and `voices/` are kept forever. `retention` never deletes
  them. A vault fix made weeks later still finds the centroid after the
  14-day audio buffer is gone.

#### `voices/` record

- One `sample` record per harvested voice clip: `name`, `source` (`owner`
  or `signal`), `host`, `start`, `end`, `duration_s`, `setup` (embedding
  model fingerprint), `embedding_b64`.
- `odsodctl voices forget <name>` removes all `voices/` samples for
  `<name>` (atomic rewrite per day file).

### Reads

| Path                               | Seam fields relied on                                                    | Used for                                     |
| ---------------------------------- | ------------------------------------------------------------------------ | -------------------------------------------- |
| Audio buffer (`lib/audio.cut`)     | 16 kHz mono s16le PCM by channel and time                                | Diarization audio and voice sample harvest   |
| `config/people.yaml`               | `name`, `entity`, `aliases`, `voices` (`host`, `interaction`, `cluster`) | Named people and vault centroid references   |
| `diarization/` (all host roots)    | `input`, `outcome`, `clusters`, `setup` via `paths.local_roots()`        | Centroids referenced by `people.yaml`        |
| `voices/` (base state root)        | `name`, `source`, `setup`, `embedding_b64`                               | Owner and signal samples                     |
| `utterances/dictation/` or `text/` | `dic` records (`start`, `end`, `outcome`) across host roots              | Owner sample harvest (cut from `mic`)        |
| `events/signals/` and `text/`      | `sys` lines and `speaking` intervals across host roots                   | Single-speaker non-owner signal harvest      |
| `config/config.json`               | Section `diarization` and `common`                                       | Models, thresholds, harvest and retry limits |

### Outside dependencies

| System or library               | Used for                                                       |
| ------------------------------- | -------------------------------------------------------------- |
| `sherpa-onnx` (extra `diarize`) | Offline speaker segmentation and ONNX speaker embedding on CPU |
| `numpy`                         | L2 normalization, cosine similarity, centroid averages         |
| `lib/download`                  | Pinned model downloads with SHA-256 and size checks            |

- `sherpa-onnx` sits in the optional extra `diarize` in `pyproject.toml`.
  The `machine` repo's `daemon:setup` installs the extra on the base.
- Pinned models: pyannote segmentation-3.0 ONNX and the chosen embedding
  ONNX model. The embedding model choice, SHA-256 and size are set by
  `docs/investigation` (spike) and bench.

### Internal design

#### Module layout

```
components/diarization/
├── __init__.py       SUBSYSTEM = "diarization"
├── contract.py       DiarizationRecord, Segment, ClusterInfo, VoiceSample
├── config.py         DiarizationConfig
├── match.py          L2 norm, cosine, threshold/margin, chunk linking, overlap (pure)
├── people.py         Parse and validate config/people.yaml (pure, lib/glossary pattern)
├── harvest.py        Select pending dictation and signal sample ranges (pure)
├── models.py         Pinned models and lib/download setup
├── engine.py         Diarizer protocol and SherpaDiarizer
├── pipeline.py       Harvest, cut, chunk, embed, match, append
├── cli.py            typer: diarize setup|run, voices list|forget
└── tests/
```

#### Process model

- Interactions runs `odsodctl diarize run` with `os.nice(10)` under an
  `asyncio.Semaphore(1)` shared across all host roots on the base, with
  `timeout_s` and `max_attempts` ([ADR-0016](0016-interactions.md)).
- Recorder roots diarize `mic`. Desktop roots diarize `sys`. Desktop `mic`
  stays the owner and is not diarized.
- The child appends one record to the host root's `diarization/<day>.jsonl`.
  Interactions reads it through `diarization.contract`, renders the
  document, and publishes it once.
- A crash after the `diarization/` record and before the document reuses
  the existing record. Diarization does not run again.

#### Algorithm

1. **Harvest.** In a bounded step (`harvest_max_s` of audio per run),
   harvest pending `dic` and signal samples from all host roots into the
   base's `voices/` stream.
2. **Cut.** Cut the interaction range with `lib/audio.cut`. Missing audio
   writes `outcome: expired`; all zeros write `outcome: empty`.
3. **Chunk.** Split the audio into chunks of at most `max_chunk_s`
   (1800 s), so a 3 h recorder talk stays within RAM.
4. **Diarize.** Per chunk, run sherpa-onnx `OfflineSpeakerDiarization`
   (segmentation-3.0 plus the embedding model).
5. **Embed.** Per cluster, embed up to 30 s of clean segments of at least
   `min_sample_s` (1.5 s) and take the L2-normalized mean.
6. **Link.** Link clusters across chunks when cosine similarity is at
   least `chunk_link_threshold`.
7. **Merge.** Merge the most alike pair of centroids while their cosine is
   at least `cluster_merge_threshold` (0.6); the merged centroid is the
   duration-weighted mean and the ids are numbered again by first speech.
8. **Number.** Number clusters by first speech: `c0`, `c1`, and so on.
9. **Match.** Compute each person's print as the L2-normalized mean of
   their trusted samples. A cluster takes a name only when its cosine score
   is at least `voiceprint_threshold` and leads the next person by at least
   `voiceprint_margin`. Otherwise its label is `Speaker N` (`Speaker 1`,
   `Speaker 2`, …).

#### Voiceprints and the vault feedback loop

- `config/people.yaml` lives in the brain vault and is linked into
  `~/.config/odsod-daemon/`, the same pattern as `config/glossary.yaml`
  ([ADR-0021](0021-glossary.md)). It holds names and references only, never
  embeddings. Agents edit it by hand, and unknown keys are kept.

  ```yaml
  - name: Alice Example
    entity: "[[wiki/entities/alice-example]]"
    aliases: [Alice]
    voices:
      - host: <host>
        interaction: <interaction id>
        cluster: c1
  ```

- Enrollment is the owner's choice (owner decision, 2026-12-04). Only the
  people the owner lists in `people.yaml` get voiceprints: the daily
  collaborators. The vault ingest adds `voices` references only to existing
  entries and never adds a person for a voice. Everyone else is named by
  `cluster_vote` in meetings and stays `Speaker N` outside them.
- `odsodctl bench voices [--days 14]` suggests `voices` references, and
  writes nothing. For each listed person, it takes meeting clusters whose
  `sys` lines the browser names clearly (at least 10 s, at least 80% one
  name). It then checks each cluster against the person's other voices: a
  cosine of at least 0.8, and at least 0.2 ahead of the next person. A
  clear cluster that agrees is `add`, a listed one that no longer agrees
  is `drop`. The agent edits `people.yaml` from that list, so the prints
  grow as attribution gets better.
- With few prints, an unknown voice always lands near one of them (a
  stranger scored 0.77 against a colleague; genuine prints 0.85 to 0.94).
  So `voiceprint_threshold` stays strict at 0.8: a miss costs a
  `Speaker N` or falls back to the browser vote, never a wrong name.
- `diarize run` reads centroids from every host root on the base
  (`paths.local_roots()`), keyed by `(host, interaction, cluster)`. A
  voice fixed from a laptop meeting then matches on a recorder talk.
- A print is computed at match time from trusted samples. There is no
  separate print file. Trusted sample sources:
  - **vault:** centroids referenced by `people.yaml`, read from
    `diarization/`. A reference also overrides an auto-name for that
    cluster.
  - **owner:** dictation clips (`dic` records cut from `mic`), stored in
    `voices/`, capped at `max_samples_per_speaker`.
  - **signals:** `sys` lines where the browser names exactly one non-owner
    for the whole line. Always stored in `voices/`, but used for matching
    only when `use_signal_samples` is true (off until bench shows they are
    clean).
- Prints never learn from their own auto-names.
- A model change invalidates samples whose `setup` model differs. They are
  skipped with a warning.
- `odsodctl voices list` prints each known name with its sample counts and
  total seconds per source. `odsodctl voices forget <name>` deletes that
  name's `voices/` samples; the vault entry is removed by editing
  `people.yaml`.
- `odsodctl config check` validates `people.yaml`.

#### Names in interactions and bench seam

- Pure speaker assignment lives in `components/interactions/speakers.py`
  ([ADR-0016](0016-interactions.md)):
  - Desktop `mic` is the owner.
  - Recorder `mic` takes the overlapping cluster (padded 0.2 s, nearest
    turn within 1 s): cluster name, or `Speaker N`, or `Room` if
    diarization did not run.
  - Desktop `sys` follows `interactions.speaker_precedence`:
    `signals_first`, `voiceprint_first` or `cluster_vote` (a cluster takes
    a browser name when that name covers at least 60% of the cluster's
    browser-covered time). Default is `cluster_vote` (calibration bench).
- Bench ([ADR-0019](0019-bench.md)) adds a `diarization` setup kind that
  runs `odsodctl diarize run` and `odsodctl run interactions --once` in the
  sandbox:
  - Interaction cases include recorder roots and save `lines.json`,
    `signals.json` and a draft `reference_speakers.yaml` (line ID to true
    name).
  - Leave-one-out: the sandbox drops `people.yaml` references and `voices/`
    samples from the case's own interaction or time range, so a case never
    matches its own centroid.
  - Measures: `speaker_accuracy` (`interactions` AC-4, AC-22),
    `cluster_accuracy` (AC-22), `voiceprint_far` (AC-23) and `diarize_rtf`
    (AC-24).

### Failure modes

| Fault                          | Behavior                                            | Fault code                |
| ------------------------------ | --------------------------------------------------- | ------------------------- |
| Extra or models missing        | `failed`; publish with fallback names               | `diarization-unavailable` |
| Child process timeout or crash | Retry `max_attempts`, then `failed`; publish        | `diarization-unavailable` |
| Audio expired                  | `expired`; publish with fallback names              | none                      |
| Bad `people.yaml`              | Warning; match with no people; `config check` fails | none                      |

- A missing or wrong name never stops or drops a document
  ([interactions PRD](../prd/interactions.md) AC-24).
- `diarization-unavailable` is reported in `run/health/pipeline.json` with
  severity `Warning` ([ADR-0010](0010-contracts-and-runtime.md)) and clears
  on the next successful diarization run.

### Config

Section `diarization` (embedding model choice and tuned defaults are set by
`docs/investigation` (spike) and bench):

```json
{
  "diarization": {
    "enabled": false,
    "threads": null,
    "segmentation_model": "set by docs/investigation (spike) and bench",
    "embedding_model": "set by docs/investigation (spike) and bench",
    "min_duration_on_s": null,
    "min_duration_off_s": null,
    "cluster_threshold": 0.8,
    "cluster_merge_threshold": 0.6,
    "max_chunk_s": 1800,
    "chunk_link_threshold": null,
    "voiceprint_threshold": 0.8,
    "voiceprint_margin": 0.05,
    "min_sample_s": 1.5,
    "max_samples_per_speaker": null,
    "harvest_max_s": null,
    "use_signal_samples": false,
    "timeout_s": null,
    "max_attempts": null
  }
}
```

- `enabled` defaults to `false`. With `enabled: false`, interactions skips
  the child process and produces byte-identical documents.
- `interactions.speaker_precedence` lives in the `interactions` section
  ([ADR-0016](0016-interactions.md)) and defaults to `"cluster_vote"`.
- The calibration bench chose these values on 12 meetings with browser
  names: [investigation](../investigation/2026-12-04-diarization-calibration.md).

### Tests

- Pure core table tests (`components/diarization/tests/`):
  - `match.py`: L2 normalization, cosine similarity, threshold and margin
    gates, cross-chunk cluster linking, overlap assignment.
  - `people.py`: valid YAML, unknown keys preserved, malformed entries.
  - `harvest.py`: dictation and single-speaker non-owner signal range
    selection, caps and `harvest_max_s` bound.
- Component tests with a fake `Diarizer`: `ok`, `empty`, `expired`,
  missing extra/models, child retries and fallback, `voices list` and
  `voices forget`, `config check` on `people.yaml`.
- System test (`tests/test_diarization.py`, CI): fake diarizer on a
  recorder root and a desktop root. Checks known names, `Speaker N`,
  publish-once after the record, fallback on failure, and a `people.yaml`
  reference naming the matching voice in the next interaction
  (`interactions` AC-3, AC-8, AC-24).
- Live model test (`pytest -m live -k diarization`): real models on four
  spliced LibriVox readers, two enrolled from other clips. Asserts
  clusters separate, the two enrolled voices get named, and the two
  unknown voices stay `Speaker N`.

### Build without hardware

- An agent builds and tests the pure core, the I/O shell, interactions,
  bench and CI system tests with the fake `Diarizer` and audio fixtures.
- Needs real models on the host: the spike investigation, the `-m live`
  test, and owner bench validation on at least 10 accepted interaction
  cases (`interactions` AC-4, AC-22 to AC-24).

## Alternatives considered

### A resident `speakers` service with a `closed` stream

- Rejected: adds a systemd unit, a trigger stream and idle RAM. A child
  process per interaction keeps the GIL out of `pipeline` with no idle
  cost.

### Base64 embeddings inside a vault YAML file

- Rejected: biometric data would enter the synced vault and its git
  history, where deletion is hard. Agents edit names and references cleanly
  in `people.yaml` with no daemon CLI needed on other hosts.

### `odsodctl voices enroll` during vault ingest

- Rejected: editing `people.yaml` matches the `glossary.yaml` pattern
  (ADR-0021) and works from any host with the vault.

### Owner prints from desktop `mic` lines

- Rejected for now: dictation (`dic`) is close-talk with no echo risk.
  Desktop `mic` lines can be added later if bench shows a recorder-mic
  mismatch.

### Using signal samples for matching from day one

- Rejected: a bad browser speaking indicator would poison a voiceprint.
  Store signal samples from day one, but keep `use_signal_samples: false`
  until bench proves them clean.

### Diarizing full audio without chunking

- Rejected: a 3 h recorder talk needs about 700 MB as float32. Chunking at
  1800 s with cross-chunk centroid linking bounds RAM.

### Core dependency instead of the `diarize` extra

- Rejected: ADR-0009 already reserves `diarize`, satellites do not need
  `sherpa-onnx`, and the missing-extra fallback path stays tested.

## Consequences

- Interaction documents outside meetings replace "Room" and "Others" with
  known names or stable `Speaker N` labels, and publish once after
  diarization.
- Speaker fixes in `people.yaml` improve future recordings across every
  host root on the base without owner enrollment steps.
- Biometric embeddings stay in local daemon state (`diarization/` and
  `voices/`) and never enter the vault.
- `diarization/` and `voices/` are exempt from `retention`. After an
  embedding model change, `people.yaml` references older than 14 days
  cannot be re-embedded because their raw audio is gone; those speakers
  need fresh references from new recordings.
- Each non-skipped interaction adds CPU time on the base before its
  document is published, serialized by `Semaphore(1)` at `nice(10)`.
- Splitting one utterance between two speakers is out of scope (requires
  word timestamps).
