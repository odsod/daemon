# Plan: Incremental transcript flush

- Status: Done 2026-11-30
- Depends on: [transcript](2026-11-23-transcript.md)
- Design: [ADR-0015](../adr/0015-transcript.md) "Main loop", "Day
  assignment", "Echo drop"

## Goal

- A transcript flush handles only new records and held lines, as ADR-0015
  "Main loop" says ("Each new record goes to the pure parts").
- The flush no longer takes the pipeline event loop from cleanup: no
  backlog from the writer during a busy meeting.

## Evidence (2026-11-30)

- A meeting gave a backlog of 578 utterances (48 min of speech). Whisper
  and llama stood idle while utterances waited.
- py-spy on the live pipeline, 30 s: the main thread was busy in 931 of
  970 samples. `Writer.flush` took 579 of them.
- Replay on a copy of the live state: one flush takes 80 to 125 ms, and it
  runs on each new record and every 1 s.
- Each flush rebuilds a line for every record in the window. About 5,400
  of them per flush go to `append`, which then drops them because their
  day is finished.

## Scope

- In: `Writer` in `components/transcript/writer.py`. A small helper in
  `lib/streams` to read only the new lines of a day file.
- Out: the pure parts (`lines`, `echo`, `days`, `gaps`), their decisions,
  the line format, `BacklogTracker`, and the copy in `streams.read_day`
  (later work, see "Decisions to confirm").

## Steps

1. Add `streams.read_new(path, cursor)`. The cursor is the file's inode and
   byte offset. It returns the new complete records, the new cursor, and a
   reset flag. It starts again at 0 when the file is replaced, truncated or
   removed. Table tests.
2. `Writer` keeps every input record that it has read, per stream, and
   reads only new lines on each flush.
3. Only new `text` and event records, plus held mic lines, go to
   `from_record`, the echo check and `append`. A record that gives no line,
   an appended line, a dropped echo, and a line for a finished day are
   final.
4. Open days persist across flushes. A day leaves the set when it is
   finished or falls out of the window.
5. When the UTC day changes, or an input file is replaced, the writer reads
   its window again from offset 0, the same as a restart. Keys, drops and finished days carry
   over.
6. Existing writer tests stay green without changes. Add one test: a
   flush with no new records calls `from_record` only for held lines.

## Done when

- `mise run build` passes.
- On a replay root (a copy of the live state, cut at a time T), the old
  and new writer give byte-identical transcript files, for T in a calm
  hour and in the backlog hour.
- On the same replay root, a steady flush takes under 10 ms.

## Progress log

- 2026-11-30: plan made from the backlog of the 14:00 UTC meeting.
- 2026-11-30: incremental writer done. Replays (calm hour, backlog hour,
  midnight finish) give byte-identical transcripts. Steady flush on the
  backlog replay: 9 ms, was 94 ms. The first flush after a start or a new
  day reads the whole window, as before.
- 2026-11-30: review fix: `read_new` counted records, so a replaced or
  truncated input file hid new records. It now keeps an inode and offset,
  and the writer reads its window again on a reset.

## Decisions to confirm

- `streams.read_day` returns a copy of every record on each call.
  Segmentation (every 100 ms) and the cleanup lane (every item) also pay
  this cost. This plan leaves it. Measure again after the writer change
  and decide then.
