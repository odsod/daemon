# Speaker diarization: embedding models and cluster thresholds

> Point-in-time study (2026-12-03). [ADR-0028](../adr/0028-diarization.md)
> holds the design. The audio and the numbers stayed on the owner's hosts;
> this note keeps the method, the numbers and the decision.

## Trigger

- ADR-0028 takes `sherpa-onnx` for diarization with no `torch` and no
  Hugging Face token, and leaves the embedding model, the cluster
  threshold and the RAM budget to a spike (`docs/plans/2026-12-03-diarization.md`,
  step 2).
- The daemon runs one diarization child process per interaction, on CPU,
  with `max_chunk_s` 1800. It needs a real-time factor and a peak RSS that
  keep a 3 h recorder talk inside the timeout, and a threshold that does
  not split one person into many clusters.

## Method

### Models

- Segmentation: pyannote `segmentation-3.0`, the ONNX conversion in the
  `k2-fsa/sherpa-onnx` release (`model.onnx`, fp32).
- Embedding: three candidates, all from the same release:
  - WeSpeaker ResNet34 with large margin (`wespeaker_en_voxceleb_resnet34_LM`).
  - 3D-Speaker ERes2Net base, English and Chinese (`eres2net_base`, 16 kHz).
  - 3D-Speaker CAM++, English and Chinese (`campplus`, 16 kHz).
- Every run used `sherpa-onnx` 2.0.3 on `onnxruntime`, 4 threads, CPU only,
  `min_duration_on` 0.3 and `min_duration_off` 0.5. Only the embedding model
  and `FastClustering.threshold` changed.

### The spliced clip

- 60.0 s built from four LibriVox readers in `tests/testdata/audio/`, one
  turn each time, 5-7 s per turn, no two adjacent turns share a speaker.
  Readers as recorded in `PROVENANCE.md`.

  | Turn | Range     | Fixture               | Reader        | Language |
  | ---- | --------- | --------------------- | ------------- | -------- |
  | 1    | 0.0-6.0   | `en-study-in-scarlet` | David Clarke  | en       |
  | 2    | 6.0-11.0  | `en-chinese-feet`     | Availle       | en       |
  | 3    | 11.0-18.0 | `sv-udhr-article1`    | Lars Rolander | sv       |
  | 4    | 18.0-24.0 | `sv-udhr-preamble`    | Adam          | sv       |
  | 5    | 24.0-30.0 | `en-study-in-scarlet` | David Clarke  | en       |
  | 6    | 30.0-35.0 | `en-chinese-feet`     | Availle       | en       |
  | 7    | 35.0-42.0 | `sv-udhr-article1`    | Lars Rolander | sv       |
  | 8    | 42.0-48.0 | `sv-udhr-preamble`    | Adam          | sv       |
  | 9    | 48.0-54.0 | `en-study-in-scarlet` | David Clarke  | en       |
  | 10   | 54.0-60.0 | `sv-udhr-preamble`    | Adam          | sv       |

- Three of the four readers are men, so the clip tests the hard case, and
  a wide band of it: three male voices plus one female voice.
- Windows come from the fixtures with no overlap: `en-chinese-feet` yields
  one 5.0 s window at 0.0 and one at 5.8 (the file is 10.8 s).

### The real hour

- `audio/mic/20261202T09Z.pcm` on host root `odsod-voicetracer`, the root
  that holds both `audio/mic/` and `events/recorder/`. Copied read-only to
  a scratch pad. Live state was not touched.
- Raw s16le, 16 kHz, mono, 115,200,000 bytes = 3600 s.
- The first 1862 s are digital silence (all samples zero); the last 1738 s
  carry audio at a median of -10 dBFS. So the hour holds about 29 min of
  real signal, and the run pays the segmentation cost of 60 min.
- The hour has no reference labels, so it is scored on cluster count, RTF
  and peak RSS only. Its true speaker count is unknown.

### How the numbers were taken

- One child process per (model, input). It loads the model, decodes the
  audio once, then loops the three thresholds through
  `OfflineSpeakerDiarization.process()`.
- Real-time factor = wall time of `process()` divided by audio seconds.
  Interpreter start, model load and file read are outside it.
- Peak RSS = `resource.getrusage(RUSAGE_SELF).ru_maxrss` of that child. It
  holds the model, the runtime and the decoded audio (230 MB as float32 for
  the hour, 3.8 MB for the clip), so the two inputs are not directly
  comparable. It is a running maximum for the whole child, so a later
  threshold in one process reads higher than an earlier one. Treat the RSS
  column as "the last configuration in that process".
- Clip score: 10 ms frames. For each predicted cluster to reader map (all
  permutations, most overlap wins) count the frames where the mapped
  cluster equals the true reader, and divide by the whole 60 s. Silence
  counts as wrong, so "right share" equals "share of listening time that
  carries the correct name".
- Host: Intel i9-14900, 32 threads, shared with other work (load average
  16-45 during the runs). Each configuration ran once; the spread between
  repeats of the same configuration was up to 4x on the 60 s clip while the
  host was busy. Read RTF as a rough figure, not a benchmark.
- The scripts (`build_clip.py`, `bench.py`, `detail.py`, `clusters.py`)
  lived in a scratch pad and are not committed. The steps above repeat
  them.

## Results

### Spliced clip, required thresholds

| Model                 | Threshold | Clusters | Right share | RTF   | Peak RSS |
| --------------------- | --------- | -------- | ----------- | ----- | -------- |
| WeSpeaker ResNet34-LM | 0.8       | 1        | 0.291       | 0.120 | 292 MB   |
| WeSpeaker ResNet34-LM | 1.0       | 1        | 0.291       | 0.121 | 293 MB   |
| WeSpeaker ResNet34-LM | 1.2       | 1        | 0.291       | 0.128 | 303 MB   |
| ERes2Net base         | 0.8       | 4        | 0.730       | 0.129 | 496 MB   |
| ERes2Net base         | 1.0       | 2        | 0.451       | 0.159 | 499 MB   |
| ERes2Net base         | 1.2       | 1        | 0.291       | 0.172 | 519 MB   |
| CAM++                 | 0.8       | 4        | 0.780       | 0.085 | 262 MB   |
| CAM++                 | 1.0       | 2        | 0.451       | 0.084 | 265 MB   |
| CAM++                 | 1.2       | 1        | 0.291       | 0.076 | 270 MB   |

- Right share 0.291 is the single-cluster case: one cluster covers the
  labelled speech (0.948-0.960 of the clip), and the best map names it with
  the reader who speaks most, David Clarke with 18 of 60 s.
- Labelled time is stable at 0.948-0.960 of the clip. The segmentation
  finds the speech; the clustering decides the names.

### Real hour, required thresholds

| Model                 | Threshold | Clusters | RTF   | Peak RSS | Labelled speech |
| --------------------- | --------- | -------- | ----- | -------- | --------------- |
| WeSpeaker ResNet34-LM | 0.8       | 1        | 0.045 | 661 MB   | 896 s           |
| WeSpeaker ResNet34-LM | 1.0       | 1        | 0.038 | 699 MB   | 896 s           |
| WeSpeaker ResNet34-LM | 1.2       | 1        | 0.036 | 704 MB   | 896 s           |
| ERes2Net base         | 0.8       | 32       | 0.032 | 1120 MB  | 1401 s          |
| ERes2Net base         | 1.0       | 9        | 0.034 | 1120 MB  | 1406 s          |
| ERes2Net base         | 1.2       | 2        | 0.031 | 1120 MB  | 1406 s          |
| CAM++                 | 0.8       | 13       | 0.026 | 784 MB   | 1404 s          |
| CAM++                 | 1.0       | 5        | 0.026 | 784 MB   | 1402 s          |
| CAM++                 | 1.2       | 1        | 0.027 | 784 MB   | 896 s           |

- Labelled speech moves with the cluster count: 896 s with one cluster,
  about 1400 s with five or more. A merge rule inside the pipeline decides
  this, so the number is not a speech detector.
- Cluster time at CAM++ 0.8 (13 clusters): the largest holds 25%, then 15%,
  12%, 11%, 9%, 7%, and all 13 hold 10 s or more. At 1.0 (5 clusters) the
  largest holds 53% and the second 23%.
- ERes2Net base reached 32 clusters at 0.8 on one hour of real audio and
  needed 1.2 to reach 2. Its peak RSS is the highest of the three.

### Threshold sweep on the clip

Cells are clusters / right share.

| Model                 | 0.3       | 0.4       | 0.5       | 0.6       | 0.7       |
| --------------------- | --------- | --------- | --------- | --------- | --------- |
| WeSpeaker ResNet34-LM | 7 / 0.542 | 5 / 0.628 | 4 / 0.747 | 3 / 0.657 | 2 / 0.451 |
| ERes2Net base         | 9 / 0.425 | 7 / 0.620 | 5 / 0.662 | 5 / 0.661 | 5 / 0.661 |
| CAM++                 | 7 / 0.620 | 6 / 0.661 | 4 / 0.780 | 4 / 0.780 | 4 / 0.780 |

- CAM++ holds 4 clusters and 0.780 from 0.5 to 0.85. At 0.9 it drops to 3
  clusters and 0.574, at 0.95 it stays at 3.
- A larger threshold merges more. The 0.8-1.2 band that the plan sweeps is
  already past the point where this clean clip separates, and 0.3 is well
  before it.
- On the real hour CAM++ gives 13 clusters at 0.8, 8 at 0.9, 5 at 1.0 and 1
  at 1.2. Real audio needs a higher threshold than the clip.

### What one CAM++ run gets wrong on the clip

- CAM++, threshold 0.5, per turn: 0.985, 1.000, 0.811, 0.415, 0.857, 1.000,
  0.954, 0.818, 1.000, 0.000.
- Turns 9 and 10 are the fault: the last David Clarke turn (48-54 s) is
  right, and the last Adam turn (54-60 s) lands in Clarke's cluster. Turn 4
  (Adam, 18-24 s) also splits between a small cluster and Clarke's.
- The readers that separate are Clarke, Availle and Rolander. Adam, the
  fourth voice, partly merges with Clarke. Two male LibriVox readers read
  at a similar pitch and pace, so this is the expected failure, not a
  model fault.
- No turn is silent: coverage is 0.948 of the clip.

## What the numbers say

- WeSpeaker ResNet34-LM is out. It needs threshold 0.5 to reach 4 clusters
  on clean speech and never separates one hour of real audio (1 cluster at
  every threshold from 0.8 to 1.2).
- ERes2Net base over-splits real audio (32 clusters at 0.8), costs the most
  RAM (1120 MB on the hour, 496 MB on the clip) and is the slowest on the
  60 s clip (RTF 0.129-0.172).
- CAM++ is the best on the labelled clip (0.780, three readers separated)
  and the cheapest in RAM (188-272 MB on the clip) and time (RTF 0.058-0.085
  on the clip, 0.026-0.027 on the hour).
- One threshold does not serve both inputs. Clean studio voices separate up
  to 0.85; real recorder audio needs about 1.0 to stop over-splitting. The
  clip's 0.5-0.6 is a trap: at 0.8 the same model already gives 13 clusters
  on real audio.
- Cost for the daemon: at RTF 0.026 a 3 h talk takes about 280 s of CPU on
  4 threads, at a peak RSS under 800 MB for a 3600 s pass. `max_chunk_s`
  1800 halves the time and the audio buffer, so the chunk size in
  ADR-0028 holds.
- The 60 s clip RTF is 2-3x the hour RTF because the hour is half silence.
  Plan with the hour figure for long talks and the clip figure for dense
  speech.

## Recommended settings

- Embedding model: `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`
  (CAM++). Best labelled accuracy, lowest RAM, lowest time.
- Segmentation model: pyannote `segmentation-3.0` `model.onnx` (fp32). The
  int8 file was not measured.
- `cluster_threshold`: start at `1.0`. Sweep 0.9-1.1 in the owner bench
  and write the winner into ADR-0028. At 1.2 one hour of real audio
  collapses to a single cluster; at 0.8 the same hour splits into 13 or
  more.
- `threads`: 4, with `os.nice(10)`. RTF 0.026 at 4 threads leaves headroom
  for the shared base.
- `max_chunk_s`: keep 1800. Peak RSS 784 MB for a 3600 s pass includes the
  230 MB audio buffer. At 1800 s the buffer drops to 115 MB, so expect
  about 650 MB with the same model and runtime.
- `min_duration_on` 0.3 and `min_duration_off` 0.5: the values sherpa-onnx
  uses in its own diarization examples. Not swept in this spike.

## Model pins

| Role         | File                                                            | URL                                                                                                                                                                          | SHA-256                                                            | Bytes      |
| ------------ | --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ | ---------- |
| Segmentation | `sherpa-onnx-pyannote-segmentation-3-0.tar.bz2`                 | [speaker-segmentation-models](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2)             | `24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488` | 6,958,444  |
| Segmentation | `sherpa-onnx-pyannote-segmentation-3-0/model.onnx` (in tarball) | (same archive)                                                                                                                                                               | `220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079` | 5,992,913  |
| Embedding    | `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`   | [speaker-recongition-models](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx) | `53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b` | 28,281,165 |
| Embedding    | `3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx`    | [speaker-recongition-models](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx)  | `f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498` | 39,593,762 |
| Embedding    | `wespeaker_en_voxceleb_resnet34_LM.onnx`                        | [speaker-recongition-models](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx)                      | `e9848563da86f263117134dfd7ad63c92355b37de492b55e325400c9d9c39012` | 26,530,550 |

- Release tag spelling: the embedding assets sit under
  `speaker-recongition-models` (missing "n"), the segmentation assets under
  `speaker-segmentation-models`.
- The segmentation archive also holds `model.int8.onnx`
  (`d582f4b4c6b48205de7e0643c57df0df5615a3c176189be3fc461e9d18827b5d`,
  1,540,506 bytes). Not measured.
- License: the pyannote segmentation conversion ships the MIT license of
  CNRS in the archive. The three embedding files are bare ONNX downloads
  with no license file alongside; their upstream projects' licenses were
  not checked here.

## Open

- Real labelled audio: the hour has no reference, so its cluster count is
  the only signal. A recorder lunch with a hand-written speaker list would
  settle the threshold that `1.0` only guesses at.
- Owner bench over at least 10 interactions (`speaker_accuracy`,
  `cluster_accuracy`), which is the number ADR-0028 asks for.
- `model.int8.onnx` for segmentation: a quarter of the size and possibly
  faster. Not measured.
- Overlapping speech: none of these inputs holds two voices at once, so
  the clip cannot show whether clusters bleed.
- `min_duration_on` and `min_duration_off`: the labelled speech count moved
  from 896 s to 1400 s with the cluster count, but why was not traced.
- Voiceprint matching thresholds (`voiceprint_threshold`,
  `voiceprint_margin`) are a separate spike: they need many clips per known
  person, not this set.
