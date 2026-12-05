# Plan: The vault holds interactions

- Status: Done 2026-12-05
- Depends on: [2026-12-04-structured-transcripts](2026-12-04-structured-transcripts.md)
- Design: [ADR-0030](../adr/0030-vault-holds-interactions.md); PRDs
  [`live-transcript`](../prd/live-transcript.md) AC-12,
  [`publishing`](../prd/publishing.md)

## Goal

- The vault gets interaction documents only. Daily transcripts stay in
  state on the base.
- Speech lines carry `heard` when cleanup changed the text.
- A test proves retention keeps transcripts and streams.

## Scope

- In: `components/transcript/` (`SpeechLine.heard`, `lines.from_record`),
  a retention test, docs.
- In, outside the repo: the vault target's `types` in the base config; one
  brain pull request that removes `raw/transcripts/` and its readers.
- Out: an archive target; `odsodctl interactions rebuild`; `heard` in old
  days; `raw/segments/` in the vault.

## Steps

1. ADR-0030, ADR-0029 and ADR-0017 amendments, PRD wording.
2. `heard` in speech lines; tests for present, absent, and other `null`
   fields kept.
3. Retention test: only old audio is deleted, in every host root.
4. Review by a fresh agent.
5. Merge; install from git on both hosts; vault target
   `types: ["interactions"]` on the base; restart `pipeline`.
6. Brain pull request: remove `raw/transcripts/`, the `AGENTS.md` route,
   the `index.base` view, and the transcript reads in
   `glossary-usage.py`.

## Done when

- `mise run build` passes.
- Live: today's file has a line with `heard`; `odsodctl retention` leaves
  the transcript count unchanged; publish sends no new transcripts.
- Brain: `raw/transcripts/` is gone; `glossary-usage.py` runs.

## Rollback

- Revert the brain pull request first, so `raw/transcripts/` and the
  ingest route for `.jsonl` are back.
- Then set the vault target back to `["transcripts", "interactions"]` and
  restart `pipeline`. The target keeps its name, so publish sends the
  days finished in between and nothing it delivered before.

## Progress log

- 2026-12-05: owner decided the vault gets interactions only; plan made.
- 2026-12-05: review found 3 Medium issues; all fixed. Merged (#89), both
  hosts installed from git with capture kept running. Vault target is
  `["interactions"]`; retention kept all 27 transcripts; a live laptop
  line has `heard`. Brain PR removed `raw/transcripts/`.
