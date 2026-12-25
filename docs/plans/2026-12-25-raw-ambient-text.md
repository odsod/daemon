# Plan: Ambient lines without the LLM

- Status: Active
- Depends on: the clean transcript step in the `brain` vault, merged first
- Design: [ADR-0012](../adr/0012-speech.md) "Cleanup",
  [ADR-0016](../adr/0016-interactions.md),
  [live-transcript](../prd/live-transcript.md) AC-5,
  [interactions](../prd/interactions.md) AC-15

## Goal

- An ambient line keeps the words that whisper wrote. No LLM touches it.
- Dictation is unchanged: same model, prompt, guards and time limit.
- The vault agent makes the clean transcript of each interaction it keeps.

## Evidence

- [Cleanup value](../investigation/2026-12-24-cleanup-value.md).
- Line breaks inside words, live ASR text of December: 2,177 breaks with no
  space around them, all inside a word or before punctuation in the sample.
- Echo removal on 11,725 mic lines of December, cleaned text against raw text:
  18 lines differ (12 kept, 6 dropped).

## Scope

- In: the ambient lane of `cleanup`, the `heard:` comment, the ambient prompt
  and its bench setting, the English guard, the docs.
- Out: dictation, the llama-server flags, lines that exist already.

## Steps

1. `filters.unwrap` with table tests.
2. `ambient` in `cleanup/worker.py`: loops, unwrap, then the empty filters.
3. Remove `prompts/cleanup.md`, `ambient_prompt` and `guard-english`.
4. Remove `heard:` from interaction documents.
5. After the `brain` change is merged: merge, then the owner installs.

## Done when

- `mise run build` passes.
- Live, after the install: the first three meetings have a document with no
  `heard:` comment and no missing lines, and `odsodctl status` shows no fault.
- One new dictation gives the same kind of text as before.

## Progress log

- 2026-12-25: plan made. Steps 1 to 4 done.

## Decisions to confirm

- `--parallel 4` stays, although only dictation uses llama-server now. Fewer
  slots free no memory with one shared cache.
- A bench setup with `ambient_prompt` is now a config error. No live config
  has one.
