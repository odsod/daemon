# Plan: Speaker diarization and voiceprints

- Status: Active
- Depends on: none
- Design: [ADR-0028](../adr/0028-diarization.md),
  [ADR-0009](../adr/0009-taxonomy-and-code-organization.md),
  [ADR-0010](../adr/0010-contracts-and-runtime.md),
  [ADR-0016](../adr/0016-interactions.md),
  [ADR-0019](../adr/0019-bench.md),
  [ADR-0021](../adr/0021-glossary.md),
  [ADR-0026](../adr/0026-portable-recorder.md),
  [ADR-0027](../adr/0027-speech-service.md),
  [`interactions` PRD](../prd/interactions.md),
  [`benchmarking` PRD](../prd/benchmarking.md)

## Goal

- Interaction documents replace "Room" (recorder `mic`) and "Others"
  (`sys` with no meeting name) with a known person's name or a stable
  "Speaker N". Each document publishes once, after diarization.
- Speaker fixes made during vault ingest feed future recordings across all
  host roots on the base, with no required owner step.
- Bench measures `speaker_accuracy`, `cluster_accuracy`, `voiceprint_far`
  and `diarize_rtf` on real interactions and picks the precedence rule
  between browser names and diarization.

## Scope

- In:
  - `diarization` component (`sherpa-onnx` on CPU, `diarize` extra, no
    `torch`), pinned models, `diarization/` and `voices/` streams,
    `config/people.yaml` vault file.
  - Interactions changes (`speaker_precedence`, front matter `diarization:`,
    `spk:` line comment, child process runner).
  - Bench support (interaction cases with recorder roots, leave-one-out
    `diarization` setup kind, four speaker measures).
  - ADR-0028, updates to ADRs 0002/0005/0006/0009/0010/0016, PRDs
    `interactions` and `benchmarking`.
  - Brain vault `people.yaml` and ingest instructions; `machine` repo
    `diarize` extra on the base.
- Out:
  - Names in daily transcripts.
  - Diarizing desktop `mic` (stays the owner).
  - Splitting one utterance between two speakers (needs word times).
  - Republishing past documents or backfilling past interactions.
  - `torch`, `pyannote.audio` and `speechbrain`.
  - Switching defaults without bench data.

## Steps

1. **Docs first.**
   - Write [ADR-0028](../adr/0028-diarization.md).
   - Update ADR-0009, ADR-0010, ADR-0016; add superseded notes to ADR-0002,
     ADR-0005 and ADR-0006.
   - Update PRDs `interactions` and `benchmarking`.
   - Write this plan and add a line to the roadmap.
2. **Model spike.**
   - Install the `diarize` extra. Run segmentation-3.0 with three embedding
     candidates: WeSpeaker ResNet34, 3D-Speaker ERes2Net and CAM++, on the
     spliced fixture and one real recorder hour.
   - Record RTF, peak RSS and cluster count in
     `docs/investigation/2026-12-xx-diarization-models.md`.
   - Pin the chosen models with SHA-256 and size.
3. **Pure core with table tests** (ADR-0028 "Internal design").
   - `contract.py`, `config.py`.
   - `match.py`: L2 norm, cosine, threshold and margin, cross-chunk linking,
     overlap assignment.
   - `people.py`: parse and validate `config/people.yaml` (`lib/glossary`
     pattern).
   - `harvest.py`: dictation and single-speaker non-owner signal ranges.
   - Register `diarization` in `tests/test_architecture.py`.
4. **I/O shell** (ADR-0028 "Components", "Writes", "Failure modes").
   - `models.py`: pins and `lib/download` (`components/parakeet` pattern).
   - `engine.py`: `Diarizer` protocol and `SherpaDiarizer`.
   - `pipeline.py`: harvest, cut, chunk, embed, match, append.
   - `cli.py`: `diarize setup`, `diarize run`, `voices list`,
     `voices forget`; `config check` covers `people.yaml`.
   - Component tests with a fake `Diarizer`: `expired`, `empty`, retries.
5. **Interactions** (ADR-0016 "Batch pass", "The document", "Config").
   - `speaker_precedence` (`signals_first`, `voiceprint_first`,
     `cluster_vote`) in `speakers.py`, with table tests.
   - `render.py`: `diarization:` front matter, `spk:` comment,
     `participants` filter.
   - `service.py`: async child process with shared `Semaphore(1)`,
     `os.nice(10)`, retries, fallback and `diarization-unavailable` fault;
     crash recovery reuses the existing record.
   - Prove `enabled=false` gives byte-identical output.
6. **System and model tests** (ADR-0028 "Tests").
   - `tests/test_diarization.py` (CI): fake diarizer on a recorder root and
     a desktop root; checks names, `Speaker N`, publish-once after the
     record, fallback on failure, and `people.yaml` reference naming the
     voice in the next interaction.
   - `-m live` test: real models on four spliced LibriVox readers, two
     enrolled from other clips; asserts cluster separation, two named and
     two `Speaker N`.
7. **Bench** (ADR-0028 "Names in interactions and bench seam").
   - Interaction cases include recorder roots and save `lines.json`,
     `signals.json` and draft `reference_speakers.yaml`.
   - `diarization` setup kind runs `diarize run` and `interactions --once`
     in the sandbox with leave-one-out exclusion of the case's own
     interaction and time range.
   - Measures: `speaker_accuracy`, `cluster_accuracy`, `voiceprint_far` and
     `diarize_rtf`.
8. **Brain and machine (separate local commits in those repos).**
   - Brain: add `people.yaml` and its link; add an `AGENTS.md` ingest step
     to resolve `Speaker N` and low-score clusters, fix the note and add a
     `voices` reference.
   - Machine: install the `diarize` extra on the base.
9. **Owner validation.**
   - Dev deploy with `diarization.enabled: true` (adds no unit, causes no
     capture restart).
   - 3 days of recorder talks and meetings; accept at least 10 interaction
     references.
   - Run the bench grid (models, `cluster_threshold` 0.8 to 1.2,
     `voiceprint_threshold` 0.55 to 0.65, the three precedence rules) and
     write the winning defaults into ADR-0028.

## Done when

- `mise run build` passes.
- `uv run pytest -m live -k diarization` passes on this host with models
  fetched.
- `odsodctl config check` passes with a `diarization` section and a
  `people.yaml` (temp root).
- `odsodctl bench report --drafts --json` shows `speaker_accuracy`,
  `cluster_accuracy`, `voiceprint_far` and `diarize_rtf` for the three
  precedence setups.
- Owner: with at least 10 accepted cases, `speaker_accuracy` is at least
  90% in meetings (`interactions` AC-4), and `interactions` AC-22 to AC-24
  hold.

## Progress log

- 2026-12-03: plan written; step 1 docs (ADR-0028, ADR edits, PRDs, plan,
  roadmap) drafted.
- 2026-12-03: core, I/O shell, interactions naming and bench speaker
  measures built and reviewed; dev deploy runs diarization live.
- 2026-12-04: calibration on 12 frozen meetings with browser names
  ([investigation](../investigation/2026-12-04-diarization-calibration.md)):
  centroid merge added; defaults `cluster_threshold` 0.8, merge 0.6,
  `voiceprint_threshold` 0.8, `cluster_vote`. sherpa kept over pyannote.
- 2026-12-04: owner decision: voiceprints only for people the owner lists
  in `people.yaml`; AC-22 is rechecked after two weeks of enrollment.
- 2026-12-04: seven daily collaborators enrolled from 34 meeting clusters;
  the first live meetings named them with no false names.
  `odsodctl bench voices` suggests new references as attribution grows.

## Decisions to confirm

- A child process per interaction, not a resident service.
- Embeddings in daemon state; the vault holds names and references only.
- `sherpa-onnx` in the `diarize` extra; `machine` `daemon:setup` installs
  it on the base.
- Owner prints from dictation; signal samples stored always, off for
  matching until bench confirms.
- `diarization:` front matter and `spk:` line comment for ingest agents.
- Default `speaker_precedence: cluster_vote` (calibration bench, 2026-12-04).
