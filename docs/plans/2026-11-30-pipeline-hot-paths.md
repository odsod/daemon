# Plan: Pipeline hot paths

- Status: Done 2026-11-30
- Depends on: [transcript flush cost](2026-11-30-transcript-flush-cost.md)
- Design: [ADR-0003](../adr/0003-filesystem-interface.md),
  [ADR-0010](../adr/0010-contracts-and-runtime.md) "Services"

## Goal

- No step in the `pipeline` service holds the event loop long enough to
  delay speech work (cleanup, transcription, transcript).
- Each step handles only new records, as the transcript writer does since
  the flush-cost plan.

## Evidence (2026-11-30, live state copy)

- `interactions` `boundaries.detect()`: 1.9 s per 30 s step on the sliced
  window, 23 s on the full window. Cause: each utterance scans every event
  (O(U x E)) and parses `at` again each time.
- `interactions` `batch.gate()`: 3.7 s. It reads `finished/` again for
  each boundary.
- Cleanup `lane()` and transcription `serve()` read and copy their whole
  input and output windows for each item: 9 to 14 ms per item.
- `streams._cache` holds 64 files; the pipeline reads 115+, so it thrashes.
  A segmentation thread uses it with no lock.
- `transcript/echo.decide` builds its indexes again for each held mic line:
  5.6 ms per held line per flush.
- `transcription/host.py:114` rewrites the health file on every inference
  call; `interactions/service.py` `waiting()` on every step.
- `lib/inference/__init__.py:156,197` makes a new `httpx.AsyncClient` per
  request; `transcription/worker.py:106` a new `WhisperClient` per item.

## Scope

- In: `lib/streams`, `transcript/writer.py` and `echo.py`,
  `cleanup/worker.py`, `transcription/worker.py` and `queue.py` and
  `host.py`, `interactions/boundaries.py`, `batch.py` and `service.py`,
  `lib/inference`.
- Out: decisions and output formats. Every output stays byte-identical.
  No new threads or processes (the speech service split is a later plan).

## Steps

1. `lib/streams`: add one class for an incremental window of day files
   (name it `Window`). It takes stream directories and a retention in
   days. `read(now)` returns the new complete records per directory, and
   a reset flag when the UTC day changed or `read_new` reports a replaced
   file; on a reset it reads the whole window again. It keeps all records
   it read per directory. Use `streams.read_new` and `streams.Cursor`.
   Table tests: new lines, partial line, day change, replaced file.
2. `transcript/writer.py`: `Writer.read()` uses `Window`. The writer tests
   and the golden replay stay the same.
3. `cleanup/worker.py` `lane()` and `transcription/worker.py` `serve()` and
   `dictation_first()`: keep one `Window` over the inputs and the outputs,
   and keep the done set (`input` ids of outputs) and the pending dict
   across items. Per item, only new records change them. A reset rebuilds
   both. The order of `queue.pending` stays the same.
4. `interactions/service.py`: the view uses `Window` instead of
   `read_day` on each step.
5. `interactions/boundaries.py` `detect()`: filter events once to `pin`,
   `meeting-start` and `meeting-end`, parse `at` once, keep sorted times,
   and use `bisect` in `cause()`, `meeting_at()` and
   `same_meeting_open()`. Same output. `batch.gate()`: read the done ids
   of `finished/` once per step into a set.
6. `transcript/echo.py`: build `completed` and the `sys` index once per
   flush in the writer, and pass them to `decide()`. Update its tests.
7. `streams._cache`: a `threading.Lock` around each use, and size 512.
8. `transcription/host.py:114` and `interactions/service.py` `waiting()`:
   write the health file only when the fault state changes.
9. `lib/inference`: one `httpx.AsyncClient` per client object, made on
   first use and closed with the client (`aclose`). One `WhisperClient`
   per worker, not per item.

## Done when

- `mise run build` passes. Existing tests pass with no change to what
  they assert (signature changes in `echo` tests are fine).
- Golden replay (orchestrator runs it): transcripts of the calm, busy and
  midnight windows are byte-identical to the old writer; interactions
  documents are byte-identical before and after.
- Bench on live state (`/tmp/agent-team/odsod-daemon/bench_hotpaths.py`):
  `detect()` 50 ms or less sliced, 1 s or less full; per-item read in
  cleanup and transcription 2 ms or less; steady transcript flush 10 ms or
  less with 20 held mic lines.

## Progress log

- 2026-11-30: plan made from the Neon concurrency review.
- 2026-11-30: steps 1-9 done. `detect()` is 18 ms on the full live window
  and 9 ms sliced; cleanup and transcription read under 0.3 ms per item;
  steady transcript flush is 2.5 ms, plus 6 ms once per flush when a mic
  line needs the echo index. `mise run build` passes, and a three-flush
  replay of the live state is byte-identical to the old writer.
- 2026-11-30: interactions replay (state cut at 2026-11-29T21:30Z and
  2026-11-30T12:00Z, interactions rebuilt from scratch): documents,
  interactions and finished streams byte-identical to the old code (23 and
  29 documents). Rebuild time 38 s -> 14 s.
