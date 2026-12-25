# ADR-0030: The vault holds interactions; transcripts stay on the base

## Status

Proposed. Amends "Daily transcript: JSONL" and the line fields in
[ADR-0029](0029-structured-transcripts.md), and the config example in
[ADR-0017](0017-publishing.md).

## Date

2026-12-05

## Context

- The vault target gets daily transcripts and interaction documents
  (ADR-0017). A daily transcript holds all ambient speech of a host and
  day, also at home and outside meetings.
- Interaction documents already hold what the owner needs in the vault:
  the cleaned text of each line, and what ASR heard when cleanup changed
  it (`heard`, ADR-0016).
- In git, a transcript stays forever: about 300 MB a year of private
  speech that nobody reads as a page (ADR-0029: readers are agents).
- Retention deletes only audio (ADR-0003 "Retention"). Streams and
  documents stay in state. The base writes the transcript of every host
  root (ADR-0024). So every day of every host is already on the base.
- ADR-0029 left `heard` out of daily records. Without the vault copy, the
  base's transcript is the place to read it.
- Owner decision (2026-12-05): the vault gets interactions only.
  Transcripts stay on the base. No archive target for now.

## Decision

- The vault target lists only `interactions` in `types`. The code does not
  change: ADR-0017 already filters by type.
- Daily transcripts stay in `state/documents/transcripts/` and
  `state/hosts/<host>/documents/transcripts/` on the base. Retention never
  deletes them. A test holds this.
- Agents read a day with `odsodctl transcript --day <d> --from --to`, on
  the base or over SSH.
- Speech lines get one optional field:

| Tag                 | Field   | Meaning                                                    |
| ------------------- | ------- | ---------------------------------------------------------- |
| `mic`, `sys`, `dic` | `heard` | What ASR heard, when cleanup changed the text; else absent |

- Since 2026-12-25 only `dic` lines can have `heard`: ambient text is what
  whisper wrote ([ADR-0012](0012-speech.md)).
- `heard` is absent when cleanup kept the text. The `null` fields of
  ADR-0029 (`end`, `lang`, `title`) stay.
- Days written before this change have no `heard`. `text/` still holds it
  on the base.
- The vault's daily transcripts and old `*-recorder.md` transcripts leave
  `raw/transcripts/`. Git history keeps them.

## Alternatives considered

### Transcripts in the vault

- Rejected: private speech in git forever, about 300 MB a year, for files
  that only agents read and the base already holds.

### An archive target off the base

- Not now: state is on the base and is never deleted. Add a target with
  `types: ["transcripts"]` when a backup is needed. No code change.

### Rebuild interactions from transcripts

- Not now: `odsodctl interactions rebuild` waits until it is needed.

## Consequences

- No new daily transcripts reach the vault.
- The base is the only copy of the daily transcripts. A lost disk loses
  them.
- `heard` lasts for all speech on the base, not only in interactions (from
  2026-12-25: for dictation only).
