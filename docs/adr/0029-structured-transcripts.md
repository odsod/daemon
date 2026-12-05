# ADR-0029: Structured transcript documents

## Status

Proposed. Amends "The daily transcript" and "`odsodctl transcript`" in
[ADR-0015](0015-transcript.md), and the transcript body in
[ADR-0016](0016-interactions.md). Amended by
[ADR-0030](0030-vault-holds-interactions.md): `heard`, and which targets
get the transcript.

## Date

2026-12-04

## Context

- The daily transcript is Markdown: one line per event in the form
  `[HH:MM:SS] <emoji> **<tag>** <text> <!-- id:<key> -->` (ADR-0015).
- Agents read it to answer questions such as "what was said from 10:15 to
  10:40". Today that needs a regex, the date and zone from the
  frontmatter, and a sort, because lines are in arrival order.
- A line has only its local start time to the second. It has no end, no
  date and no language. Meeting and gap data are prose
  (`started: <title> (<platform> <code>)`,
  `not recording <HH:MM:SS>–<HH:MM:SS> (<cause>)`).
- The structured source, `text/`, is internal. Consumers read only the
  14-day pending window (ADR-0003); retention never deletes it. The vault
  keeps only the document.
- The vault gives daily transcripts no wiki page. Their readers are agents.
  Interaction documents are pages that the owner reads in Obsidian, and
  the wiki mirrors their names.
- Interaction lines keep newlines in `heard`, so one line spans up to six
  physical lines. Grep and line parsers then break.
- The meeting title in interaction documents is HTML-escaped
  (`BIZ &amp; BUILD`). The calendar title is not.
- Owner decision (2026-12-04): the daily transcript becomes JSONL.
  Interaction documents stay Markdown, with fixes. Transcript bodies are
  not YAML: YAML cannot be appended safely, and it is slow and hard to grep
  at 1,500 entries.

## Decision

### Daily transcript: JSONL

- Path: `state/documents/transcripts/<local-day>-<host>.jsonl`. A target
  with `transcripts` in `types` gets it under the same name (ADR-0030).
  Nothing in publishing changes
  (ADR-0017): the `finished` record's `document` names the file.
- Each record is one line of JSON, written with one `write` call, in
  arrival order, as before. The append-only, crash and restart rules of
  ADR-0015 stay. Only the line format changes.

#### Header record

The first record, written once when the file is created:

```json
{
  "kind": "header",
  "type": "transcript",
  "version": 2,
  "host": "work-laptop",
  "date": "2026-11-23",
  "timezone": "Europe/Stockholm"
}
```

- `version` 2 is this format. Version 1 is the Markdown of ADR-0015.

#### Line records

Every other record is one transcript line:

| Field   | Type           | Meaning                                                        |
| ------- | -------------- | -------------------------------------------------------------- |
| `kind`  | `"line"`       | Fixed                                                          |
| `id`    | string         | The line key of ADR-0015 (utterance ID, `note:<ts>`, …)        |
| `tag`   | string         | `mic`, `sys`, `dic`, `nfo`, `pin`, `mtg` or `gap` (ADR-0015)   |
| `start` | local ISO time | The line time of ADR-0015, with milliseconds and offset        |
| `end`   | local ISO time | Utterance end or gap range end; `null` for `nfo`, `pin`, `mtg` |
| `text`  | string         | The text of ADR-0015's table, as a person reads it             |

Extra fields by tag:

| Tag                 | Field      | Meaning                                                 |
| ------------------- | ---------- | ------------------------------------------------------- |
| `mic`, `sys`, `dic` | `lang`     | Language of the `text` record, or `null`                |
| `mic`, `sys`, `dic` | `heard`    | What ASR heard, when cleanup changed it; else absent    |
| `mtg`               | `event`    | `start` or `end`                                        |
| `mtg`               | `platform` | `meet`, `teams`, …                                      |
| `mtg`               | `code`     | Meeting code                                            |
| `mtg`               | `title`    | Meeting title on `start`; `null` on `end`               |
| `gap`               | `gap`      | `not-recording` or `untranscribed`                      |
| `gap`               | `cause`    | Gap cause (ADR-0015 table) or the untranscribed reason  |
| `gap`               | `channels` | The channels of the range: `["mic"]`, `["sys"]` or both |

Example:

```json
{
  "kind": "line",
  "id": "sys-20261203T080136.670Z",
  "tag": "sys",
  "start": "2026-12-03T09:01:36.670+01:00",
  "end": "2026-12-03T09:01:38.902+01:00",
  "text": "We don't want to disturb Eelis typing.",
  "lang": "en"
}
```

- A record holds the common fields and only the extra fields of its tag.
  `null` appears only where the tables say so.
- Times are local with the offset, as in interaction documents. A string
  sort is correct except in the hour when the clock goes back. Readers
  that sort parse the time.
- `text` keeps the prose for `mtg` and `gap`, so a reader that wants only
  text needs no extra fields.
- JSON escaping replaces the Markdown rules: no `<!--` escape, and no
  newline-to-space rule. One record is still one physical line.

#### Restart

- The writer reads the `id` of each complete record to rebuild its keys.
  The partial-last-line rule of ADR-0015 stays.

#### Migration

- Existing `.md` days are converted once, at cut-over, in state (all host
  roots) and in the vault. The writer and `odsodctl` know only `.jsonl`.
- The conversion takes `end`, `lang`, and the typed `mtg` and `gap` fields
  from the streams, which still hold every line of the converted days.
- Each converted day gets a new `finished` record and a `delivery` record
  with the new sha256, so publish sends nothing again. The vault copies
  change in one brain pull request.
- Interaction documents are rewritten in place by the rules below. Their
  file names do not change.
- The vault's older `*-recorder.md` transcripts are not daemon documents.
  They stay as they are.

### `odsodctl transcript`

`odsodctl transcript [--day YYYY-MM-DD] [--from HH:MM[:SS]] [--to HH:MM[:SS]] [--json]`

- `--from` and `--to` are local times in the selected day. A line is in
  the slice when `from <= start < to`. Either bound can be left out.
- Output is in `start` order, not file order.
- Text: one line per record, `[HH:MM:SS] <emoji> **<tag>** <text>`, the
  line form of ADR-0015 without the key comment. Whitespace in `text`
  collapses to single spaces.
- `--json`: one document: `day`, `host`, `finished`, `lines`. `lines`
  holds the line records as they are in the file.
- On a satellite, `--from` and `--to` pass over SSH with the other options
  (ADR-0024).

### Interaction documents: Markdown, fixed

- The format of ADR-0016 stays: YAML frontmatter, then
  `[HH:MM:SS] **<name>:** <text> <!-- id:<input>[ spk:<cluster>][ heard: <text>] -->`.
- Each line is one physical line. `heard` has its whitespace collapsed to
  single spaces, as `text` has.
- signals unescapes HTML entities in the meeting title where it reads it.
  The title is then the same text in `meeting.title`, `title` and the H1.

## Alternatives considered

### Keep Markdown, add a JSONL sidecar

- Keeps the vault file readable in Obsidian.
- Rejected: two files per day to deliver and keep in step, and no reader
  needs the Markdown page.

### YAML body

- Rejected: no safe append, slow to parse at this size, and multi-line
  entries break grep.

### JSONL for interaction documents too

- Rejected for now: they are pages for the owner and the wiki mirrors
  their names. A meeting is short, and the daily JSONL holds the same
  utterances by `id`. Add a sidecar if agents need speaker names in a
  slice.

### UTC times in the records

- Sorts as strings in all cases, and matches the internal streams.
- Rejected: agents and the owner ask in local time, and interaction
  documents already use local times with the offset.

### Keep old Markdown days

- A day keeps the format it was created with, and `odsodctl` reads both.
- Rejected: two parsers and two writers forever, and the vault holds two
  formats. The streams still hold every line of the old days, so the
  conversion loses nothing.

## Consequences

- An agent slices a day with one `jq` filter, or with
  `odsodctl transcript --from --to`.
- The vault keeps end times, languages and typed meeting and gap data
  after the internal streams leave.
- The daily transcript is no longer readable as a page in Obsidian.
- The brain vault's ingest must accept `.jsonl` in `raw/transcripts/`
  before the first `.jsonl` day is delivered.
- Vault `raw/` changes once, for the migration.
- `odsodctl transcript --json` changes: line fields `time` and `key`
  become `start` and `id`, with the new fields added.
