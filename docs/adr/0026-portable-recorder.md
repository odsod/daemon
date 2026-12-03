# ADR-0026: Portable recorder

## Status

Accepted

## Date

2026-11-30

## Context

- ADR-0024 names this case: "A handheld recorder is a satellite that
  uplinks by USB (later plan)."
- Device: Philips VoiceTracer DVT2075. Measured on the laptop
  (2026-11-30):
  - USB mass storage, `10d6:1101` (Actions), serial
    `CA4512482ADF0FEEEE`, one vfat filesystem with no partition table,
    label `Philips`, 7.8 GB.
  - Recordings go to `RECORD/<SCENE>/RECnnn.WAV`, one folder per scene
    (Memo, Meeting, Music, Personal). Names hold no date and restart
    after a delete.
  - Personal scene, PCM: WAV, 16-bit, 48 kHz, stereo, 1,536 kbit/s.
    11 h fill the 8 GB. The WAV holds no time: its `fact` chunk is zeros.
  - The only times are the FAT times, in the recorder's local clock with
    no zone. `REC002.WAV`: created 18:43:54, modified 19:04:42, length
    1,247.5 s. Created + length = modified, within 0.5 s. `REC001.WAV`
    (42 s): 4 s apart.
  - The kernel shows FAT times as UTC (no `tz=` option, `sys_tz` 0): the
    UTC fields of the file time are the recorder's local wall time.
  - The DVT2075 has no mic sensitivity setting. Speech near it clips: 1.6%
    of the samples of `REC001.WAV` are at full scale.
- Host facts: udisks2 2.11 and polkit 127 run on both hosts. udisks gives
  polkit the details `drive.serial`, `drive.vendor`, `drive.model`,
  `id.uuid` and `id.label`. Over SSH, or from a user unit, polkit denies a
  mount by default (no active session). `ffmpeg` is installed on both
  hosts. `dbus-fast` is already a dependency.
- Today the components expect two channels per host root, `mic` and
  `sys`: transcript's day finish and echo check, and interactions'
  boundaries.
- Sync is one way (ADR-0024): a satellite keeps its own copy of its host
  root and appends the new bytes to the base's copy. That needs one
  writer per host root. A recorder visits several hosts.
- Owner decisions (2026-11-30):
  - Plug the recorder into any host that has it in config. That host
    moves the recordings off the recorder, converts them to the daemon's
    audio format, and writes them into the recorder's host root on the
    base. Then it unmounts the recorder and powers it off. No owner steps
    beyond the plug-in.
  - The base holds the only copy of the recorder's host root.
  - A recording leaves the recorder only when the base has placed it.
  - Store only the 16 kHz mono audio of ADR-0003. The recorder's 48 kHz
    stereo adds nothing to transcription, and its mic clips.
  - The recorder's clock is an estimate of the true time. That is fine.
  - Personal scene, PCM. No microSD card for now.
  - Only recorders set up in config are touched.

## Decision

### Purpose

- Make a portable recorder a host: its talks go through the same
  pipeline as a laptop's, into the transcript and interaction documents.
- PRDs: `portable-recorder`, `install-and-upgrade` (the polkit rule),
  `health-and-control` (faults and status).
- Adds the capability "Portable recording" to the table in ADR-0002.

### Layers

| Layer    | Job                                                           | Knows about        | Runs on                    |
| -------- | ------------------------------------------------------------- | ------------------ | -------------------------- |
| Device   | Find a set-up serial, mount, list the files, read their times | The recorder model | The host with the recorder |
| Convert  | Each file to 16 kHz mono s16le with `ffmpeg`                  | Audio formats      | The host with the recorder |
| Place    | Write one recording into the host root: audio, then events    | The host root      | The base only              |
| Pipeline | Segmentation, transcription, transcript, interactions         | Nothing new        | The base, as any host root |

- The seam between the host and the base is one command on the base:
  `odsodctl recorder place`. A recording goes in, a result comes out.
  The base never sees a recorder model, a FAT time or a WAV file.
- The base is the only writer of the recorder's host root,
  `state/hosts/<name>/` (ADR-0024). No other host keeps a copy, and sync
  does not touch it.

### Components

| Component  | Service                     | Job                                                         |
| ---------- | --------------------------- | ----------------------------------------------------------- |
| `recorder` | `pipeline`, any role        | Device and Convert layers; calls `place`; ejects the device |
| `recorder` | `odsodctl recorder place`   | Place layer, on the base                                    |
| `install`  | `odsodctl install --system` | Writes the polkit rule for the set-up recorders             |

- On the base, the runner finds the new host root (it scans
  `state/hosts/` every 60 s) and runs the per-host components for it.

### The `place` command

```
odsodctl recorder place --name <name> --meta '<json>' < <16 kHz mono s16le>
```

- On a satellite, `recorder` runs it as `ssh <common.base> odsodctl …`
  (the SSH of ADR-0024). On the base, it runs it in process.
- `--meta` (pydantic model `Recording` in `components/recorder/contract.py`):
  `file` (path on the device), `size`, `created`, `modified`, `start`,
  `length_s`, `format`, `paused`, `from_host`, and `pcm_bytes` (the
  size of the converted audio).
- Output, one JSON line: `{"result": "placed" | "done" | "skipped",
  "reason": …}`. `done`: this recording was placed before (same `file`,
  `created`, `size`). Exit 0 for each of them; exit 1 for an error, with
  nothing to delete.
- Steps:
  1. Check, against the `imported` records of the host root:
     - `start > now + 60 s` → `skipped`, `future`.
     - `start < end of the last import - 2 s` → `skipped`, `overlap`. An
       overlap up to 2 s (auto divide, clock jitter) is cut from the new
       audio's start. A recording that ends inside the cut is
       `skipped`, `overlap`.
     - `start + length < now - retention` → `skipped`, `expired`.
  2. Read stdin in chunks of at most 1 MB and write them to the hour files
     `audio/mic/<YYYYMMDDTHH>Z.pcm` at the byte offset of their time
     (ADR-0003), in whole samples (an odd byte waits for the next
     chunk). The bytes of a cut overlap are read and dropped before the
     first write. Recordings are placed oldest first, after the last
     import, so files grow forward; a gap is a hole. Writes go forward
     only: segmentation reads an hour file as its bytes land
     (`mask.read_limit`) and never reads behind its cursor. The
     `overlap` check keeps each write after the last import, so it is
     also after the segmentation cursor.
  3. Check that the bytes read are exactly `pcm_bytes`, and match
     `length_s` (within 1 s). Else exit 1: the
     recording stays on the device. From here, the recording's end is
     its start plus the bytes read, not `length_s`.
  4. `fsync` each hour file and its directory.
  5. Append `start` and `stop` to `events/capture/`, then `imported` to
     `events/recorder/`, and `fsync` both. Then answer `placed`.
- A crash or a lost connection before 5: no `imported` record, so the
  next call places the recording again at the same offsets with the same
  bytes. Segmentation may already have read the first bytes. It does not
  read them again, because its cursor is past them, and the second write
  is the same bytes.
- One `place` per host root at a time: a lock file in the host root's
  `run/`.

### Writes

In the recorder's host root on the base, by `place`:

| Path                           | Kind   | Records and fields beyond the seam                       |
| ------------------------------ | ------ | -------------------------------------------------------- |
| `audio/mic/<YYYYMMDDTHH>Z.pcm` | Audio  | Format per ADR-0003: 16 kHz mono s16le, at the true time |
| `events/capture/<day>.jsonl`   | Stream | `start` and `stop` per recording, as ADR-0011            |
| `events/recorder/<day>.jsonl`  | Stream | `imported` and `skipped`                                 |

- `start`: `channel` `mic`, `audio_start`, `prev_end`, and `ts` = the
  recording's start (after a cut overlap: the last import's end). `stop`: `reason` `recorder`, and `ts` = the
  recording's end. Each record goes in the day file of its own `ts`, not
  of the time `place` runs: transcript keys its day finish and gap ranges
  on these `ts` values.
- So transcript sees the time between recordings as "off", as for a
  stopped capture. Its gap line names the cause `recorder`.
- `imported`: the `Recording` fields and `end`. `skipped`: the
  `Recording` fields and `reason`. A `skipped` record is written once per
  recording (`file`, `created`, `size`) and reason. Both go in the day
  file of their `ts`, the time `place` ran.
- On the device, by `recorder`: deletes each file after `placed` or
  `done`.
- Health faults go in the pipeline's health file (ADR-0010) of the host
  that has the fault.

### Reads

| Path                               | What it relies on                                                         |
| ---------------------------------- | ------------------------------------------------------------------------- |
| udisks objects on the system bus   | `Drive.Serial`, `Block.Drive`, `Filesystem.MountPoints`                   |
| `<mount>/<profile files glob>`     | The recordings and their FAT times                                        |
| `events/recorder/` (base, `place`) | The last import, and the recordings placed before                         |
| `config/config.json`               | Section `recorder`; `common.role`, `common.base`, `common.retention_days` |

### Outside dependencies

- udisks2 over the system D-Bus, with `dbus-fast`: find, mount, unmount
  and power off.
- A polkit rule from `odsodctl install --system`:
  `/etc/polkit-1/rules.d/50-odsod-daemon-recorder.rules`. It allows
  `org.freedesktop.udisks2.filesystem-mount`, `filesystem-unmount-others`
  and `power-off-drive` for the owner's UID, only when `drive.serial` is
  a set-up serial. Any other disk stays with the default rules.
- `ffmpeg`, as a subprocess on the host with the recorder.
- `ssh` to the base, as sync uses it (ADR-0024).
- `notify-send`, as dictation uses it (ADR-0013).

### Internal design

#### Find

- At start, `recorder` reads udisks' `GetManagedObjects`, then follows
  `InterfacesAdded` and `InterfacesRemoved`. A block with a filesystem
  whose drive has a set-up serial starts a run. No polling, no udev rule,
  nothing read before the serial matches.
- The USB serial is the only unique ID. The vendor and product
  (`10d6:1101`) belong to a common chip, and the label `Philips` to every
  unit of the model.
- If the filesystem already has a mount point (the desktop automount),
  the run uses it. Else it calls `Filesystem.Mount` with
  `auth.no_user_interaction`.

#### Profiles

- A profile holds what one recorder model does: the files glob
  (`RECORD/*/REC*.{WAV,MP3}`), the formats, and how to read the start
  time. Profiles are in code, with tests. Config names one per device.
- Profile `philips-dvt`: start = the UTC fields of the file's `statx`
  birth time (the vfat creation time), read as wall time in the host's
  zone (the recorder's clock has no zone). With no birth time, start =
  modified - length and `paused` is false. Length from the WAV header
  (frames / rate), or `ffprobe` for MP3. `paused` when
  `modified - (start + length) > 10 s`: the audio after the pause is
  placed early by that gap. This is a known limit, not a fault. The
  recorder closes a file up to 6 s after its last sample with no pause
  (2 s FAT modified times), so a shorter limit flags every file.

#### Run, on the host with the recorder

- After the mount and the file list, the notification "Recorder:
  sending N recordings (H h M min) to the base" (PRD `portable-recorder`
  "Behavior").
- Per file, oldest first:
  1. Convert with `ffmpeg -nostdin -i <file> -ac 1 -ar 16000 -f s16le`
     to a temp file in `state/tmp/recorder/` (on disk: 8 h is 920 MB,
     too much for the tmpfs `run/`). A nonzero exit → `recorder-file`,
     keep the file, go on.
  2. Send the temp file to `place` (over SSH, or in process on the base)
     with its size as `pcm_bytes`, then delete the temp file. A stream
     that ends early (an SSH drop, a crash) has fewer bytes than
     `pcm_bytes`, so `place` never commits a part. `ffmpeg` runs as a
     subprocess and the SSH stream goes through asyncio pipes, so the
     event loop stays free.
  3. `placed` or `done` → delete the file from the device. `skipped` →
     keep it, and name it in the notification. An error → keep it, and
     stop the run.
- Then `Filesystem.Unmount` (it flushes the deletes), `Drive.PowerOff`,
  and the notification "Recorder: sent N recordings. Safe to unplug."
  (singular "1 recording" for one; "K kept on the recorder." when files
  stay).
- Base not reachable: no file moves, all stay on the device. Unmount,
  power off, and the notification "Recorder: base not reachable.
  Recordings kept."
- Unplugged during a run: `ffmpeg` fails and the mount is gone. The run
  stops with no `recorder-file` fault, and the notification "Recorder:
  unplugged during transfer. Plug in again." The file stays on the
  device; the next plug-in places it again.
- A device is handled once per plug-in: a failed eject or mount does
  not start a new run until the device goes away and comes back.
- Some recorders come back on USB by themselves after the power-off. A
  device that comes back within 60 s of an eject after a full run is
  ignored until its next plug-in. An unplug during a run sets no such
  wait, so the owner can plug in again at once.
- One run at a time per host.

#### Channels of a host root

- A host root with `events/recorder/` is a recorder root: its only
  channel is `mic`. Any other root has `mic` and `sys`. `place` makes
  `events/recorder/` before it writes audio.
- Not the `start` records: capture writes a `start` for one channel when
  that stream comes back, so a window can hold only `mic` starts on a
  host with both channels. Not the `audio/` folders: capture and sync
  make `audio/mic/` and `audio/sys/` one after the other.
- transcript's day finish and echo check, and interactions' boundaries,
  use only the host root's channels. With no `sys`, the echo check keeps
  each `mic` line at once, with no hold.
- interactions names a recorder root's `mic` lines "Room", not
  `owner_name`: the recorder hears everyone at the table. "Room" is a
  label, not a person, so `participants` leaves it out (owner decision,
  2026-12-02, after the laptop test).

#### Load on the base

- Each host root's transcription worker sends one request at a time.
  whisper-server takes requests in order. So a live host waits at most
  one recorder request. No priority queue. `portable-recorder` AC-7
  checks it.
- A recorder root has a large backlog right after a run. The backlog
  fault tracks only the base's own host root, so this gives no fault.
- Segmentation crosses a hole one 32 ms frame at a time (about 7 µs
  per frame with no hour file). A recorder unused for a week gives a
  hole of 19 M frames. In a hole, segmentation jumps over hour files that
  do not exist, to the start of the next one. Silence inside a file is
  still read frame by frame.

### Failure modes

| Fault                               | Does                                            | Code                       |
| ----------------------------------- | ----------------------------------------------- | -------------------------- |
| Mount denied (no polkit rule)       | No run. Error with the fix: `install --system`  | `recorder-mount` (Error)   |
| Base not reachable                  | No run. Recordings stay on the device           | none; a notification       |
| Unplugged during a run              | Stops. The next plug-in places the rest         | none; a notification       |
| `ffmpeg` fails on a file            | Keeps the file. Others go on                    | `recorder-file` (Warning)  |
| Older than the audio period         | `place` skips it. It stays on the device        | `recorder-file` (Warning)  |
| Time in the future or overlap > 2 s | `place` skips it. It stays on the device        | `recorder-clock` (Warning) |
| No disk space on the base           | `place` exits 1. Nothing is deleted             | `recorder-disk` (Error)    |
| Unmount or power off fails          | The run is done. The notification says to eject | none; a notification       |

- A Warning clears when the next run has no such file.
- The `expired` Warning names the file and says to delete it from the
  recorder by hand: the daemon never deletes a file the base does not
  have.
- `odsodctl status` shows, per recorder root, the last import time and
  the recorder audio that waits for transcription (count and minutes of
  utterances with no `text`).

### Config

```json
"recorder": {
  "devices": [
    { "name": "odsod-voicetracer", "serial": "CA4512482ADF0FEEEE", "profile": "philips-dvt" }
  ]
}
```

- `name`: the host root name on the base. It must pass `paths.check_host`.
- `serial`: udisks `Drive.Serial`.
- `profile`: a profile name from code.
- Set the same devices on every host that may get the recorder. No
  devices (the default): `recorder` does not start.

### Tests

- Find: a fake udisks behind a small protocol. A disk with an unknown
  serial is never mounted or read (AC-6).
- Profile: table tests for birth time to UTC and `paused` (AC-5).
- `place`: a generated tone as stdin. Hour file offsets, holes,
  `start`/`stop`, `imported`; each skip reason; a short stream exits 1
  and writes no record (AC-5, AC-8).
- `place` again after a crash before step 5: the same bytes, one
  `imported` record; a third call answers `done` (AC-4).
- Run: a fake mount dir with a fixture WAV (48 kHz stereo, made in the
  test) and `place` in process. Files go only after `placed` or `done`;
  a failed `place` deletes nothing (AC-3).
- transcript and interactions on a `mic`-only host root: the day
  finishes, no line is held (AC-10).

### Build without hardware

- An agent can build and test all of it with fixtures, the fake udisks
  and `place` in process.
- Needs the owner: the polkit rule on a real host (`install --system`
  runs as root), and the plug-in checks AC-1, AC-2, AC-7 and AC-9.

## Alternatives considered

### Each host writes a local host root and syncs it

- Rejected: sync needs one writer per host root. A laptop run and a
  desktop run on the same day give two copies that differ, and the next
  sync appends the laptop's bytes at the wrong offsets.

### Send the original files to a folder on the base, convert there

- Rejected: 690 MB per hour on the network instead of 115 MB, a folder
  and a watcher on the base, and the base must know each recorder model.
  The host also learns of a bad clock only later.

### Recordings as a new channel of the importing host

- Rejected: it mixes talks from two places, and clocks from two devices,
  in one host's transcript. The echo check would compare the laptop's
  speakers with a recorder that was not in the room.

### An `/etc/fstab` entry with the `user` option

- Rejected: it changes a file that the OS owns, and it competes with the
  desktop automount for the same disk.

### Raw FAT access with mtools, no mount

- Rejected: it writes the filesystem from user space while the desktop
  automount can mount the same disk. That can break the filesystem.

### A udev rule that starts a user unit

- Rejected: udisks signals give the same event with no rule and no unit.
  The polkit rule is needed for the mount in any case.

### Resample in Python (numpy or soxr)

- Rejected: it runs in the pipeline process and holds the GIL while live
  components run. `ffmpeg` is already on both hosts.

### Keep the 48 kHz original files

- Rejected (owner decision): 690 MB per hour against 115 MB at 16 kHz
  mono, and the pipeline uses only 16 kHz mono.

### Profiles in config

- Rejected: a new model needs a check of how it stores time and a test
  file. That is a code change in any case.

## Consequences

- The recorder's talks reach the transcript and interactions with no
  new speech code.
- transcript and interactions must accept a host root with only `mic`.
- `install --system` gains a polkit rule. A new recorder needs a config
  entry on each host and `install --system` again.
- A recording stays on the recorder until the base has placed it. Away
  from the base, the recorder holds the recordings until the next
  plug-in at a host that reaches the base.
- The original recording is gone once placed. A conversion bug would
  lose audio; the length check in `place` step 3 is the guard.
- The recorder's clock sets every time. A clock that drifts, or that
  does not change with summer time, moves its lines. The checks catch
  only large errors.
- The DVT2075 clips near loud speech. The owner controls it only by
  where the recorder stands.
