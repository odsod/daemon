# Plan: Whisper hallucinations and interaction splits

- Status: Active
- Depends on: none
- Design: [ADR-0012](../adr/0012-speech.md),
  [ADR-0014](../adr/0014-signals.md),
  [ADR-0016](../adr/0016-interactions.md),
  [ADR-0019](../adr/0019-bench.md),
  [PRD live-transcript](../prd/live-transcript.md),
  [PRD interactions](../prd/interactions.md)

## Goal

- On a labelled clip set from 2026-11-24..27, at least 97% of no-speech
  clips give no line, and at most 1% of speech clips lose their line. WER
  on speech clips is no worse than the live pass.
- One online meeting gives one interaction when no pin and no leave
  happen.

## Findings (2026-11-27, 11,667 ambient Whisper lines, both host roots)

- Most hallucinations are mic clips of 1 to 2 s. The largest group ends a
  list ("and many more.", "and so on.", "och så vidare."). Whisper goes on
  with the comma list of the glossary prompt. Next are video outros
  ("Thank you for watching!", "Tack för att ni har tittat på den här
  videon!").
- The phantom filter of cleanup has 2 phrases with an exact token match.
  Transcription drops `no_speech_prob` and `avg_logprob` from the
  `verbose_json` reply.
- 13 of 14 `meeting-end` events have `cause: tab-closed`. One missed tab
  poll ends the meeting with no grace. The same meeting starts again 10 to
  15 s later, and each change is an interaction boundary.
- Silences of 311 to 1,187 s split one open meeting 5 times.

## Scope

- In: a confidence gate and a short-clip prompt rule in transcription; a
  longer phantom list with a normalized match; the end grace for a lost tab
  in signals; no silence boundary inside an open meeting; bench measures
  for no-speech cases; a backtest on frozen data.
- Out: echo from `sys` into `mic`, translation of English lines, titles
  for untitled interactions, segmentation changes (only by owner decision
  after step 5), `silence_cutoff_s` when no meeting is open (stays 300 s).

## Steps

1. Freeze the streams of 2026-11-24..27 for both host roots in
   `~/.local/state/odsod-backtest/2026-11-24/` (done).
2. Bench: `bench cases --from <ids.jsonl>`, an empty reference means no
   speech, measures "phantom rate" and "lost speech rate" (ADR-0019).
3. Knobs, all off by default (ADR-0012, ADR-0014, ADR-0016):
   - transcription keeps `no_speech_prob` and `avg_logprob`, and gives
     `empty` with `gate: confidence` for an ambient clip above
     `speech.ambient.no_speech_max` and below `speech.ambient.logprob_min`;
   - `speech.ambient.prompt_min_s`: shorter ambient clips get no glossary
     prompt;
   - default phantom phrases from the findings, normalized match;
   - signals: `end_grace_s` also covers a lost tab;
   - interactions: no silence boundary while the same meeting is open at
     both ends of the gap.
4. Labelled clips: a sensitivity screen, then Gemini labels the sendable
   clips (owner decision, 2026-11-27). Longer clips keep the live text as
   reference and count only for lost speech.
5. Backtest grid over the knobs with `bench run`, and a replay of
   `boundaries.detect` on the frozen streams. At most 3 rounds.
6. Defaults from the best setup, PRD criteria, `mise run build`.
7. After deploy: one working day of live data against the frozen baseline.

## Done when

- `uv run odsodctl bench report` on the labelled set: phantom rate at most
  3%, lost speech rate at most 1%, WER no worse than `live`.
- The split replay gives 1 interaction for each online meeting that the
  owner confirmed, and the same splits as today when no meeting is open.
- `mise run build` passes.

## Progress log

- 2026-11-27: plan made; streams frozen (17 MB, 49 files).
- 2026-11-27: gold for the split replay: 7 online meetings on 11-24..26,
  one interaction each, also a co-working call with silences up to 20 min.

## Decisions to confirm

- A co-working call with long silences is one interaction. The parts
  between silences were short exchanges; the last part was 3 lines.
- Teams can change the meeting code when the tab title changes. This plan
  measures it in the replay and does not fix it yet.
