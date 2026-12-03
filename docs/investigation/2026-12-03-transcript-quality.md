# Transcript quality: loops, beam search and clip length

> Point-in-time study (2026-12-02 and 2026-12-03). ADR-0012 holds the
> current design. The data stayed on the owner's hosts; this note keeps the
> method, the numbers and the decisions.

## Trigger

- 2026-12-02: the owner's DVT2075 recorded a 3 h lunch (far field, a noisy
  restaurant, Swedish and English). It went through the portable recorder
  path (ADR-0026) into 563 utterances.
- The transcript gave the gist, but with five faults:
  - Whisper loops: one phrase 3-10 times in a line (9 of the first 128 lines).
  - Short filler lines ("you / how / I / oh / yeah") and empty results.
  - Name-list noise ("Kipman, Eja, Pär, Eda, Oma…").
  - Garbled names and rare words.
  - Every line labelled `Owner`.
- Whisper also slowed on noisy stretches: a 5 s clip took 12 s and a 25 s
  clip 23 s, from its temperature fallback (re-decodes when the output
  looks like a loop or has low confidence).

## Loop filter

- Research (2026-12-03, every source fetched at a pinned commit):
  - No maintained library is worth a dependency.
  - stable-ts `WhisperResult.remove_repetition` (MIT,
    [result.py#L2238](https://github.com/jianfch/stable-ts/blob/e312072cc024ae9fceb25b057d7d18524873a02b/stable_whisper/result.py#L2238-L2320)):
    drops a block of words that equals the block before it.
  - YazSes `is_repetition_loop` (Apache-2.0,
    [hallucination.py#L51](https://github.com/MSKazemi/yazses/blob/8ecfd4aeadcdeea8590754445653854ddc2ae82a/src/yazses/postprocess/hallucination.py#L51-L107)):
    4 copies for one word, a cut-off last copy. It returns False for any
    non-ASCII letter, so it never fires on Swedish.
  - Meetily `clean_repetitive_text`: too weak (x5 goes to x3) and too
    strong (removes a real "no no").
  - whisper.cpp 1.9.5 server: `no_context` is always true, so earlier text
    does not cause loops. `--no-fallback` has no effect in the server.
- Fact that placed the filter: cleanup's length guard rejects an LLM reply
  under half the source. An LLM that removes a x5 loop fails the guard, and
  the raw loop goes through (`raw_reason: guard-length` on the lunch).
- Decision: `filters.loops` in cleanup, before the LLM. One copy of a 2-8
  word phrase with 3+ copies, or a word with 4+; a cut-off copy goes; the
  kept copy starts at a sentence start when one is in reach.
- Result on the lunch's 599 ASR lines: 32 changed, each read by hand. No
  real repeat lost ("no no", "yeah, yeah, yeah" stay).
- Not caught: near-repeats with small changes, filler runs and name lists.
  Those need whisper's per-word probabilities (open).

## Beam search

- Before: every ambient request was greedy (whisper-server `beam_size`
  -1). Dictation runs on Parakeet on the CPU (ADR-0022), so the GPU whisper
  does ambient work only, and minutes of transcript latency are fine.
- The bench (ADR-0019) has 734 clips, all with draft references that equal
  the live output, so a word error rate would favour the live setup.
  Measured on proxies instead.
- Bench, 300 ambient clips, large-v3, speech-to-text only:

  | Setup                | Median | p90    | Loops | Known phantoms | Changed vs greedy |
  | -------------------- | ------ | ------ | ----- | -------------- | ----------------- |
  | greedy               | 2.26 s | 3.72 s | 2     | 1              |                   |
  | beam 5               | 2.40 s | 4.14 s | 2     | 4              | 139 clips         |
  | beam 5 + entropy 2.8 | 2.32 s | 3.95 s | 2     | 4              | same as beam 5    |

- Read by the owner: from 3 s beam mostly fixes words and grammar
  ("kämlade … galen var sprung lunt på scen" → "himlade … sprang runt på
  scenen"). Under 3 s it invents more ("Vadå?" → a YouTube outro phrase).
  It keeps fillers and often drops case and punctuation; cleanup restores
  those. One 8 s Swedish clip came back as an English loop.
- Decision: beam 5 for ambient clips from 3 s (`ambient.beam_size`,
  `ambient.beam_min_s`). `entropy_thold` 2.8 changed no clip and is not
  sent.

## Clip length

- Segmentation cut at any 0.5 s pause (`min_silence_ms: 500`). On the
  desktop's last 7 days: 6,290 utterances, median 2.6 s, 56% under 3 s, and
  83% followed by the next utterance on the same channel within 2 s.
- What the studied tools use:

  | Tool                                                                 | Cut                                         |
  | -------------------------------------------------------------------- | ------------------------------------------- |
  | [Meetily](../research/meetily.md)                                    | 500 ms live, 2000 ms batch                  |
  | [WhisperX](../research/whisperx.md)                                  | packs VAD pieces up to 30 s                 |
  | [Handy](../research/handy.md)                                        | 30 s chunks (5-40 s) at pause midpoints     |
  | [hyprwhspr](../research/hyprwhspr.md)                                | 2.0 s of quiet                              |
  | [YazSes](../research/yazses.md)                                      | rough live pass, full batch pass at the end |
  | [VoxD](../research/voxd.md), [OpenWhispr](../research/openwhispr.md) | 500 ms, 200 ms (dictation)                  |

  Meetily found that 400 ms broke a 26-minute meeting into 322 clips that
  made whisper invent text, and that 2000 ms held clips open on continuous
  system audio. Here `max_s` (28 s) closes every clip.

- Re-cut: the busiest hour of 2026-12-01 (09 UTC, mic and sys) was copied
  into a sandbox root, cut with each `min_silence_ms`, and transcribed with
  beam 5 from 3 s:

  | `min_silence_ms` | Clips | Median | Under 3 s | Words | Loops / phantoms | Whisper time |
  | ---------------- | ----- | ------ | --------- | ----- | ---------------- | ------------ |
  | 500              | 802   | 2.7 s  | 54%       | 9,342 | 4 / 1            | 56 min       |
  | 1500             | 430   | 4.4 s  | 45%       | 9,286 | 4 / 1            | 21 min       |
  | 2000             | 412   | 6.4 s  | 39%       | 9,253 | 4 / 1            | 30 min       |

  The 2000 ms time includes live load on the shared GPU.

- Merged clips against their 500 ms parts (1500 ms): of 172, 109 had the
  same words, 48 had more (split words joined: "mc | P" → "MCP"), and 5 had
  under 60%. At 2000 ms: 183 merged, 9 under 60%.
- Gains: whole sentences, joined words, fewer edge phantoms ("Hehehehe |
  Yeah. | Det är så..." → "since we are named way our agent is named wayne
  …").
- Risk: whisper can skip the start of a long clip that begins with short
  fragments (sys 09:33: four lines at 500 ms, none at 1500 ms, the last one
  at 2000 ms). About 5-9 clips an hour.
- Decision: `min_silence_ms` 1500 for both ambient channels. Dictation cuts
  at its hold, not with the cutter, so it does not change.

## Open

- References: correct about 50 mixed clips so the bench can score real
  accuracy, not proxies.
- Pack neighbour utterances at transcription time (WhisperX style) and
  split the text back by segment timestamps: the same context as longer
  cuts, with fine lines and no skipped starts.
- A gate on whisper's per-word probability and `avg_logprob` for filler
  runs and name-list noise.
- A nightly second pass: diarization, long-form whisper, beam 5.
- Swedish-tuned large models (KB-Whisper) for Swedish lines.
