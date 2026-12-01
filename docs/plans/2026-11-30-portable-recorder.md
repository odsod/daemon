# Plan: Portable recorder

- Status: Done
- Depends on: [speech service](2026-11-30-speech-service.md)
- Design: [ADR-0026](../adr/0026-portable-recorder.md),
  [ADR-0024](../adr/0024-base-and-satellites.md),
  [`portable-recorder` PRD](../prd/portable-recorder.md)

## Goal

- A set-up recorder plugged into the base or a satellite has its
  recordings placed in `state/hosts/<name>/` on the base, deleted from the
  device, and the device ejected, with no owner step.
- The recorder's talks reach the transcript and interaction documents at
  the recorder's times.

## Scope

- In: component `recorder` (place, device, profiles, service),
  transcript and interactions for host roots with only `mic`, the polkit
  rule in `install --system`, faults and status.
- Out: other recorder models, MP3 tests beyond the length read, a
  priority queue for whisper (ADR-0026 "Load on the base"), push, PR and
  deploy.

## Steps

### R1: `place`, base side

- `components/recorder/`: `__init__.py`, `contract.py` (`Recording`,
  `PlaceResult`, `Imported`, `Skipped`), `config.py` (`devices`), `place.py`,
  `cli.py`. Register `odsodctl recorder` in `cli.py`.
- `place.py`: ADR-0026 "The `place` command", steps 1-5. Write with the
  capture writer pattern (`capture/writer.py`, `lib/audio.hour_file`),
  forward only. `start` and `stop` per ADR-0026 "Writes".
- Tests first: tone stdin → offsets, holes, records; each skip; short
  stream exits 1 with no record; retry after a crash before step 5 → same
  bytes, one `imported`; third call `done` (AC-4, AC-5, AC-8).

### R2: host roots with only `mic`

- ADR-0026 "Channels of a host root": one helper gives a root's channels
  from the folders under `audio/`; transcript (`days.finish`,
  `echo.decide`) and interactions (`boundaries` horizon) use it.
- `transcript/gaps.py`: cause `recorder` for `stop` with
  `reason: recorder`.
- Segmentation: jump over missing hour files in a hole (ADR-0026 "Load
  on the base").
- Tests first: a mic-only root with two recordings → the day finishes
  with no hold, a gap line between them, the last interaction closes
  (AC-10). Existing tests stay the same.
- Review: Neon on R1 and R2, then a fix cycle.

### R3: device side

- `udisks.py`: a small protocol and a `dbus-fast` system-bus version
  (ADR-0026 "Find").
- `profiles.py`: `philips-dvt` (ADR-0026 "Profiles").
- `service.py`: ADR-0026 "Run, on the host with the recorder". On a
  satellite, `ssh` with the options of `sync/plan.py`. Faults per
  ADR-0026 "Failure modes".
- `services/pipeline.py`: `recorder` in `COMPONENTS` and `SATELLITE`.
- Tests first: fake udisks; an unknown serial is never mounted (AC-6);
  fixture WAV in a fake mount, `place` in process; files go only after
  `placed` or `done`; a failed `place` deletes nothing (AC-3).

### R4: install, health, status

- `install --system`: polkit rule from the owner's config serials; no
  rule with no devices.
- `health/snapshot.py` `SEVERITY`: the four codes; ADR-0010 fault table.
- `odsodctl status`: last `imported` time per recorder root.
- `install-and-upgrade` and `health-and-control` PRDs: one line each.
- Review: Neon on R3 and R4, then a fix cycle.

### R5: hardware test (orchestrator and owner)

- Install on the desktop (dev install or merged PR, owner's choice), the
  config entry, `sudo odsodctl install --system`, plug in.
- Then the laptop over SSH.

## Done when

- `mise run build` passes.
- System test: fake mount and fixture WAV → `recorder` run → `place` →
  `odsodctl run speech --once` and `run pipeline --once` with fake
  inference servers → transcript lines at the recording times and a
  finished day.
- R5: AC-1, AC-2 and AC-9 checked on the desktop and the laptop.

## Progress log

- 2026-11-30: plan made. ADR-0026 Accepted.
- 2026-11-30: R1 done. `components/recorder/` with `Recording`,
  `PlaceResult`, `Imported` and `Skipped`, the `devices` config section,
  `place` and `odsodctl recorder place`. Tests: hour offsets and holes, a
  recording over the hour and UTC midnight, every skip reason, the 2 s cut,
  a short stream, a crash retry and `done`, and the CLI. `mise run build`
  passes.
- 2026-11-30: R2 done. `lib.audio.channels` reads a root's channel
  folders; transcript's day finish and echo, and interactions' horizon,
  use them, so a mic-only root holds no line and closes its last talk.
  Gaps name the cause `recorder`, and segmentation jumps a hole that
  spans a missing hour file. Tests: unit, a recorder root through
  transcript and interactions (AC-10), and the 3-day hole crossing.
- 2026-11-30: R3 done. `udisks.py` (the protocol and the system-bus
  `GetManagedObjects` with `InterfacesAdded`/`InterfacesRemoved`),
  `profiles.py` (`philips-dvt` FAT times, WAV/MP3 length, paused) and
  `service.py` (mount, ffmpeg, place, delete, eject, notify, faults).
  `recorder` runs in `pipeline` on the base and a satellite; `place` now
  does its file I/O and flock off the event loop. Tests: unknown serial
  (AC-6), a base import, a kept file on a failed place (AC-3), mount
  denial, a clock skip that clears, and an unreachable base over the
  fake ssh. `mise run build` passes.
- 2026-11-30: Fix cycle 1. `place` buffers odd chunks, rejects an empty
  stream for a recording with a length, derives the end and records from
  the bytes read, cuts an overlap explicitly from the previous end, and
  skips a recording that ends inside the cut. Skips dedupe by recording,
  and `events/recorder` is keyed by the record's `ts`. `audio.channels`
  reads `events/recorder`, which `place` creates. Tests cover each
  finding and two concurrent places on one host root.
- 2026-11-30: R4 done. `install --system` writes the recorder polkit rule
  for the set-up serials and removes it with no devices. The four recorder
  fault codes have severities and show in status instead of
  health-unreadable. `odsodctl status` lists each recorder root's last
  imported ts in text and JSON. ADR-0010 and the two PRDs name the rule,
  the faults and the status line.
- 2026-11-30: Fix cycle 2. `ffmpeg` converts to a temp file before
  `place`, which now requires `pcm_bytes`; a failed conversion commits
  nothing. A device is handled once per plug-in, udisks job signals are
  ignored, and bus errors reconnect with backoff. Unplug stops the run
  with its own notification; only future and overlap skips warn; the
  remote error reason reaches the disk fault. `AlreadyMounted` reuses the
  mount, `ffprobe` errors stay local, install refuses a broken config,
  and `ControlPath` is quoted.
- 2026-11-30: System test done. A fake mount with a 48 kHz stereo WAV
  goes through the real recorder service (real ffmpeg, fake udisks),
  then `run speech --once` and `run pipeline --once` with the fake
  inference servers. It checks the imported host root, the utterance and
  text times, and the voicetracer transcript line. No production bug
  surfaced.
- 2026-11-30: PRD match. The start and end notifications use the PRD
  texts; an expired file is a `recorder-file` Warning with the
  delete-by-hand advice; status shows each recorder's waiting utterances
  and minutes.
- 2026-12-01: R5 desktop. The DVT2075 imported REC001 (42 s) and REC002
  (21 min) 3 s after plug-in (AC-1), in 32 s total (AC-2), unmounted, and
  left USB 33 s later (the recorder drops USB on the stop command); the
  owner saw "Safe to unplug" (AC-9). A second plug-in found no files.
- 2026-12-01: R5 fix. On Linux vfat `st_ctime` is the change time, so
  REC002 sat 21 min late (its own "6.43 p.m." at 19:04). The profile now
  reads the creation time with `statx` (`stx_btime`), else modified -
  length. The recorder is now `odsod-voicetracer`; the two recordings were
  placed again at the right starts and the old root and vault inbox files
  replaced.
- 2026-12-01: R5 laptop. Merged main on both hosts. A 23 s recording
  with a pause went from the laptop over SSH to the base 2 s after
  plug-in (AC-1, AC-2), marked `paused`; the owner saw "Safe to unplug"
  (AC-9). The recorder came back on USB once by itself after the
  power-off and got a second mount and eject; a device back within 60 s
  of an eject is now ignored. USB links on both hosts were flaky on the
  first plug-ins (cable or socket).
