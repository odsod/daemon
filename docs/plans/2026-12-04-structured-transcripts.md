# Plan: Structured transcript documents

- Status: Done 2026-12-05
- Depends on: none
- Design: [ADR-0029](../adr/0029-structured-transcripts.md),
  [ADR-0015](../adr/0015-transcript.md) "The daily transcript",
  [ADR-0016](../adr/0016-interactions.md) transcript body;
  PRD [`live-transcript`](../prd/live-transcript.md) AC-13, AC-20

## Goal

- Daily transcripts are `<day>-<host>.jsonl` with the records of ADR-0029.
  Old `.md` days are converted, in state and in the vault.
- `odsodctl transcript --from --to` slices a day.
- Interaction documents have one physical line per transcript line and
  unescaped meeting titles, also the existing ones.
- The code knows only JSONL. No migration code is in the repo.

## Scope

- In: `components/transcript/` (contract, writer, CLI), the `heard`
  rendering in `components/interactions/render.py`, the title read in
  `components/signals/cdp.py`, and their tests and system tests.
- In, outside the repo: a one-off migration script (kept in `/tmp`, never
  committed), the live cut-over, and one brain pull request
  (`raw/transcripts/`, `raw/interactions/`, `AGENTS.md`,
  `scripts/glossary-usage.py`).
- Out: a JSONL sidecar for interactions; `heard` or `raw` fields in the
  daily records; any change to publishing; the vault's `*-recorder.md`
  files.

## Steps

1. `contract.py`: `Header`, one line model per tag group (speech, note and
   pin, meeting, gap) as a union on `tag`, a JSONL `parse_file`, and
   `format_text`. Remove the Markdown `Line`, `parse_line` and parser.
   Table tests: one record per tag, exact field sets, round trip, text
   with newlines is one physical line, a partial last line is skipped.
2. `lines.py`, `gaps.py`, `days.py`: carry `end`, `lang`, and the typed
   `mtg` and `gap` fields. `text` stays as today.
3. `writer.py`: `.jsonl` only, a header on create, keys from `id`, the
   partial-last-line truncation. Check whether a duplicate key can still
   be written; fix it only with a failing test first.
4. `cli.py`: `--from` and `--to`, sort by the parsed `start`, text without
   the key comment, `--json` with the records, options forwarded over SSH
   on a satellite.
5. `interactions/render.py`: collapse whitespace in `heard`.
   `signals/cdp.py` `list_tabs()`: unescape HTML entities in the title.
6. System tests in `tests/`: `.jsonl` days; publish delivers a `.jsonl`
   file unchanged.
7. Migration script: check the vault copies by sha256, convert each `.md`
   day per host root with data from the streams (gaps recomputed), write
   `finished` and `delivery` records, rewrite interactions in place. Has
   `--dry-run`, and a second run changes nothing.
8. Rehearse on a copy of state and the brain repo, with a config whose
   vault target is the copy.
9. Merge the pull request. Cut over: stop `pipeline`, back up `documents/`,
   `finished/` and `published/`, run the migration, install from git
   (`mise run daemon:setup`), then the satellite.
10. Brain pull request: the converted files, `AGENTS.md`, and
    `glossary-usage.py` reading JSONL. It merges before local midnight.

## Done when

- `mise run build` passes.
- `rg -n 'parse_line|<!-- id:' src/odsod_daemon/components/transcript` is
  empty, and no migration file is in the repo.
- Rehearsal: no `.md` transcripts remain; a second run changes 0 files;
  `odsodctl run transcript --once` and `odsodctl run publish --once` give
  0 new records and 0 files in the inbox; the `--from --to` slice equals
  the `jq` slice:
  `jq -c 'select(.kind=="line" and .start >= "<day>T10:15" and .start < "<day>T10:40")'`.
- Live: `odsodctl status` is healthy with no `dev` mark; no `.md` files in
  the state transcript dirs; today's `.jsonl` grows.
- Brain: no daemon `.md` transcripts in `raw/transcripts/` or `inbox/`;
  no interaction line spans two physical lines; no `&amp;` in titles;
  `scripts/glossary-usage.py` runs.
- Next day: the first `.jsonl` day is delivered once.

## Rollback

- Stop `pipeline`, remove the new `.jsonl` files, restore the backup,
  install the previous commit, start `pipeline`.

## Progress log

- 2026-12-04: plan made from the format review; ADR-0029 drafted.
- 2026-12-04: owner chose to migrate old days and interactions. ADR-0029
  "Switch-over" became "Migration"; no dual-format code.
- 2026-12-04: steps 1 to 8 done. Review found 5 code and 4 script issues;
  all fixed. Rehearsal: 24 days converted, 3,210 duplicate ids dropped
  (`2026-11-25-odsod-x1-carbon` held its day twice, after a resume from
  suspend), a second run changes nothing, publish sends nothing again.
- 2026-12-05: merged (#87) and cut over. 26 live days converted, both
  hosts installed from git with capture kept running, no file sent again.
  Brain PR moved 19 vault days and 34 interactions, and fixed
  `glossary-usage.py` for `spk:`.
- 2026-12-05: the vault stops getting daily transcripts
  ([plan](2026-12-05-vault-holds-interactions.md)), so no delivery check
  is left.

## Decisions

- `odsodctl transcript --json` breaks its line shape (`time`, `key` become
  `start`, `id`). No alias is kept.
- Daily records leave out `heard` and the `raw` flag. ADR-0030 later added
  `heard`.
- Local times with offset, not UTC, in the records.
