# ADR-0027: Speech service

## Status

Accepted

## Date

2026-11-30

## Context

- The `pipeline` service runs all speech and batch components in one
  process and one asyncio event loop (ADR-0010 "Services"). Python holds
  one GIL, so a long step in any component delays all of them.
- 2026-11-30, 14:00-15:00 UTC: a meeting gave a backlog of 578
  utterances. py-spy on the pipeline, 30 s: the main thread was busy in
  931 of 970 samples. whisper-server and llama-server were often idle
  while utterances waited.
- The Neon review of that day measured the steps that hold the loop:
  - transcript `Writer.flush`: 94 ms on each new record (fixed in the
    flush-cost plan: 9 ms);
  - interactions `detect()`: 1.9 s every 30 s, 23 s on a full window;
    `batch.gate()`: 3.7 s;
  - cleanup and transcription: 9 to 14 ms per item to read their streams;
  - calendar: iCal parsing in a worker thread, holding the GIL.
- The pipeline-hot-paths plan makes these steps incremental and linear.
  That lowers the cost, but each new batch step can bring it back. The
  loop-lag plan shows a stall, but does not prevent one.
- The systemd watchdog task runs in the same loop (ADR-0004), so only a
  stall of 120 s or more stops a service.

## Decision

### Purpose

- Speech work never waits for batch work: they run in two processes.
- Calendar polling runs in a process of its own, started by a timer.
- PRDs: `health-and-control` (service list in `odsodctl status`),
  `install-and-upgrade` (units).

### Services

| Service    | Base: components                                            | Satellite: components              |
| ---------- | ----------------------------------------------------------- | ---------------------------------- |
| `speech`   | segmentation, transcription, cleanup, parakeet              | transcription, cleanup (dictation) |
| `pipeline` | signals, transcript, interactions, publish                  | signals, sync                      |
| `calendar` | calendar, one pass per run (`odsodctl run calendar --once`) | none                               |

- Per host root on the base (ADR-0024): `speech` runs segmentation,
  transcription and cleanup; `pipeline` runs transcript, interactions and
  publish.
- `capture`, `session` and `tray` do not change.
- Both `speech` and `pipeline` keep the systemd watchdog (ADR-0004) and the
  loop-lag check (loop-lag plan).

### Units

- New: `odsod-daemon-speech.service`, the same as the pipeline unit with
  `odsodctl run speech`.
- New: `odsod-daemon-calendar.timer` and `odsod-daemon-calendar.service`
  (Type `oneshot`), in the same way as the retention timer. The timer starts
  1 min after startup and then every `calendar.poll_s` (default 300 s) after
  the last run. Only on the base.
- The target wants the speech unit and the calendar timer.

### Health

- Each service has its own health file (ADR-0010):
  `run/health/speech.json` and `run/health/calendar.json`, beside
  `pipeline.json`. A host root on the base has its own `speech.json` and
  `pipeline.json`.
- The faults of segmentation, transcription, cleanup and parakeet go to
  `speech.json`. The calendar faults go to `calendar.json`.
- `speech` and `pipeline` void their file at start, as today. The calendar
  run does not: it reads the last state of each source from its file.
- `odsodctl status` shows the `speech` unit and the calendar timer. A failed
  `odsod-daemon-calendar.service` shows as an Error while the timer stays
  active.

### Data flow

- No change. The services share only files (ADR-0003). The speech
  streams that `pipeline` reads (`text`, `utterances/*`, `coverage`) are
  append-only day files, and the readers follow them with inotify and a
  timer.

### Deploy

- The first install after this change adds two units and the timer, and
  restarts `pipeline` and `speech`. The capture unit does not change, so
  capture records with no gap.

### Changes to other ADRs

- ADR-0002, ADR-0004, ADR-0009 and ADR-0010 list `pipeline` as the one
  service for speech. This ADR replaces those lists for the components
  above. The other ADRs keep their text and point here.

## Alternatives considered

### Keep one process, make every step small

- Not enough alone. The hot-paths plan does this, and it is still done.
  But one slow step in any batch component stalls speech again, and Python
  cannot run two components at once in one process.

### Threads for batch components

- Rejected: the GIL lets only one thread run Python code at a time. A
  CPU-bound step in a thread still delays the loop (the calendar thread
  did on 2026-11-30).

### Free-threaded Python (3.14t)

- Not now: the dependencies (numpy, onnxruntime, pydantic-core) must all
  support it, and the shared caches need locks. Revisit later.

### One process per component

- Rejected: 9 more units, 9 more health files, and the same files read
  more times. Two groups (speech and batch) solve the measured problem.

## Consequences

- A slow interactions or calendar step no longer delays transcription or
  cleanup.
- One more long-running Python process and its memory. Measure it after
  the first deploy.
- `odsodctl status` lists one more service and one timer.
- Tests and docs that name `pipeline` for speech components change.
