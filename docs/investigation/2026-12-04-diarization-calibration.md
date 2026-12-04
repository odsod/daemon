# Speaker diarization: calibration on meetings with browser names

> Point-in-time study (2026-12-03 to 2026-12-04).
> [ADR-0028](../adr/0028-diarization.md) holds the design. The audio, the
> names and the per-case numbers stay on the owner's hosts; this note keeps
> the method, the totals and the decisions. People are named by role only.

## Trigger

- Diarization ran live with guessed defaults: `cluster_threshold` 1.0,
  `voiceprint_threshold` 0.6, `voiceprint_margin` 0.05 and
  `speaker_precedence` `signals_first`.
- Meeting audio expires after about 14 days, so the cases were frozen into
  the bench first (ADR-0019).

## Cases

- 12 Meet and Teams meetings from 2026-11-26 to 2026-12-03, about 8.5 h, on
  two hosts.
- Reference: only `sys` lines with one confident browser `speaking` name
  (named overlap at least 30% of the line, one name holding at least 90%),
  never the owner. The owner spot-checked 3 cases. Lines where a
  Finnish/English speaker was named on Swedish speech (15) and Whisper
  phantom lines (24) were dropped.
- 10 voices. One call holds one voice for 73 min; it is scored only for
  over-split.
- Tuning: the 7 cases up to 2026-12-01 (without the one-voice call).
  Held-out: the 4 cases of 2026-12-02 and 2026-12-03.

## Method

- `cluster_accuracy`: one-to-one map of clusters to true speakers, share of
  reference speech time in the mapped cluster. `diarize run` never reads
  browser signals, so the browser names are independent truth.
- An analysis cache (raw clusters, centroids, `ms`) lets name settings
  rerun in seconds; names are matched again on every run.
- Voiceprints: 4 recurring voices enrolled by `people.yaml` references to
  clusters at least 80% one name and at least 10 s; the other 6 stay
  unknown. Each case leaves its own clusters out. Browser signals are
  stripped (`mask: all`), so no browser name hides a miss.
- Precedence: each case runs twice; each run strips the browser signals of
  half the reference lines (`fold-1`, `fold-2`). Masked lines show recovery;
  unmasked lines show damage.
- Replay: the cases run oldest first; each case's clear clusters become
  `people.yaml` entries for the later ones, as the vault ingest does.

## Results

### Stage 1: cluster threshold alone

| `cluster_threshold` | All 12 |
| ------------------- | -----: |
| 0.80                |  73.0% |
| 0.85                |  79.4% |
| 0.90                |  83.6% |
| 0.95                |  78.1% |
| 1.00                |  74.1% |
| 1.10                |  68.0% |

- Low thresholds over-split the one-voice call and a workshop; high ones
  merge the voices of standups. No threshold reaches 85%.

### Stage 1b: engine comparison

Same cases, same line assignment, same scorer.

| Variant                                           | Tuning | All 12 | Held-out |
| ------------------------------------------------- | -----: | -----: | -------: |
| sherpa 0.9                                        |  92.7% |  83.6% |    82.3% |
| sherpa 0.8 + centroid merge 0.5                   |  94.3% |  95.6% |    90.9% |
| sherpa 0.8 + centroid merge 0.6 (chosen)          |  98.0% |  95.6% |    84.6% |
| OpenWhispr (ramp 0.6 to 0.7, merge 0.5, phantoms) |  89.1% |  94.0% |    94.3% |
| OpenWhispr thresholds without its post-pass       |      - | 55-69% |        - |
| YazSes (ERes2Net base, 1.2)                       |      - |  66.9% |        - |
| pyannote `community-1` (PyTorch, VBx)             |  94.5% |  73.8% |    83.2% |

- sherpa over-splits one voice into near copies. OpenWhispr's post-pass
  (merge the closest centroids while cosine is at least a threshold) glues
  them back; it is the main gain.
- Merge 0.5 scores better on held-out clustering, but it folds two voices
  of a two-person call into one cluster. The blended centroid then matches
  an enrolled person at 0.83 (a false name on 104 s). Over-split costs a
  `Speaker N`; under-split costs a wrong name. Merge 0.6 keeps the two
  voices apart.
- RTF: sherpa 0.06 to 0.11 on 4 threads; pyannote about 0.7 to 1.1 on CPU
  under load.
- pyannote splits the one-voice call into 7 clusters and costs about 10
  times the CPU. sherpa with the merge is ahead on every set, so the daemon
  keeps sherpa (no follow-up ADR).
- WhisperX wraps pyannote, so pyannote stands for it. Voxtype and Meetily
  were not run.

### Stage 2: voiceprints (signals stripped)

| `voiceprint_threshold` | Merge 0.5: right name | False names | Merge 0.6: right name | False names |
| ---------------------- | --------------------: | ----------: | --------------------: | ----------: |
| 0.60                   |                 96.0% |       78.9% |                     - |           - |
| 0.65                   |                 96.0% |       78.9% |                 89.7% |       67.5% |
| 0.70                   |                 76.0% |       70.2% |                 69.6% |       58.8% |
| 0.80                   |                 76.0% |       11.6% |                 69.6% |        0.3% |
| 0.85                   |                 71.1% |        1.4% |                 69.6% |        0.3% |

- Genuine prints score 0.85 to 0.94. A like-sounding unknown voice scores
  0.72 to 0.77 against every cluster of one enrolled person, so a gate
  below 0.8 names them wrongly.
- The impostors that pass lead by 0.2 to 0.35, so `voiceprint_margin`
  changes nothing at 0.8; it stays 0.05.
- The misses at 0.8 come from enrollment, not the gate: one person has only
  two enrolled clusters that match each other at 0.68.
- `use_signal_samples` was not measured (the sandbox has no live
  `voices/`); it stays off.

### Stage 3: precedence (merge 0.6, gate 0.8)

| Rule               | Masked lines (fold 1 / 2) | Unmasked lines (fold 1 / 2) |
| ------------------ | ------------------------: | --------------------------: |
| `cluster_vote`     |             98.2% / 93.6% |               98.7% / 99.7% |
| `signals_first`    |             68.2% / 71.2% |               99.7% / 99.9% |
| `voiceprint_first` |             68.2% / 71.2% |               99.0% / 99.7% |

- False names 0% to 0.3% for every rule.
- `cluster_vote` names lines the browser missed from the cluster's other
  lines, for at most 1 point of damage on lines the browser names.
- Folds strip half the lines; real flicker strips fewer, so this is an
  upper bound on the gain.

### Stage 4: replay

- With browser signals: every case 100% named, 97% to 100% right, false
  names 0% to 3% (short lines at turn boundaries).
- Signals stripped: named share stays at 0% to 9% on the first five cases,
  then reaches 53%, 82%, 99% and 93% on four of the last seven, with false
  names at most 2.5%. Three late cases stay at 23% to 35%: their voices have
  only one or two enrolled clusters, or none yet.

### Held-out test (4 cases)

| Measure                                        | Result | Target              |
| ---------------------------------------------- | -----: | ------------------- |
| Unknown voices in the right cluster (AC-22)    |   100% | at least 85%        |
| Unknown voices, nobody enrolled                |  84.6% | -                   |
| Right name, signals stripped (AC-22)           |  63.6% | at least 80% (miss) |
| Right name, browser signals (AC-4)             | 97-99% | at least 90%        |
| False names (AC-23, leave-one-out over all 12) |  0.26% | at most 2%          |
| `diarize_rtf` (AC-24)                          |   0.06 | -                   |

## Decisions

- `cluster_threshold` 0.8 and `cluster_merge_threshold` 0.6.
- `voiceprint_threshold` 0.8, `voiceprint_margin` 0.05.
- `use_signal_samples` off.
- `interactions.speaker_precedence` `cluster_vote`.
- Voiceprints only for people the owner chooses (daily collaborators);
  everyone else is named by `cluster_vote` in meetings and stays
  `Speaker N` outside (owner decision, 2026-12-04).
- The right-name share without signals (AC-22, 80%) misses on this set;
  it is bound by how many clusters each person has enrolled, and the replay
  shows it rises as the vault names clusters.

## Follow-ups

- Recalibrate the gate after a month of vault enrollment; prints from many
  meetings should lift the genuine scores of thinly enrolled people.
- `odsodctl bench voices` lists the clear clusters to add and the listed
  ones that no longer agree, so enrollment can grow between recalibrations.
- Non-meeting "Others" calibration needs owner labels (no browser names).
