# PRD: Portable recorder

- Status: Draft
- Updated: 2026-11-30
- Design: [ADR-0026](../adr/0026-portable-recorder.md),
  [ADR-0024](../adr/0024-base-and-satellites.md),
  [ADR-0003](../adr/0003-filesystem-interface.md)

## Problem

- Many talks that matter happen away from a host: a walk, a workshop
  room, a site visit, a talk at home. Ambient recording does not hear
  them.
- The owner wants these talks in the same second brain as the rest:
  in the daily transcript and as interaction documents, with no extra
  steps.
- A handheld recorder records for days on battery. It is only useful if
  getting its audio in takes no more effort than plugging in a cable.

## Behavior

- Owner records on the recorder, then plugs it into any host set up for
  it (the desktop or the laptop) → the daemon finds it within 10 s, with
  no action, and shows a notification "Recorder: sending N recordings
  (H h M min) to the base".
- Transfer done → a notification "Recorder: sent N recordings. Safe to
  unplug." The recorder is unmounted and powered off. Each recording is
  deleted from it only once the base has it on disk.
- After the transfer → the base transcribes the speech. It shows up in the
  transcript of the day it was recorded, under the recorder's own name,
  at the time it was said. Talks get interaction documents, as for any
  host.
- Owner plugs in another USB disk, or another recorder that is not set
  up → the daemon does nothing with it.
- The desktop's automount mounts the recorder first → the import uses
  that mount, and works the same.
- Owner runs `odsodctl status` → sees the recorder: last import time,
  and the recorder audio that waits for transcription.
- A large import on the base → live transcription of the hosts goes on.
  The recorder's speech waits its turn.

### When something fails

- Owner unplugs during a transfer → the notification says "Recorder:
  unplugged during transfer. Plug in again." Nothing is deleted that the
  base does not have. The next plug-in sends the rest, with no duplicate.
- A recording's time is in the future, or overlaps audio already
  imported (the recorder's clock is wrong) → it stays on the recorder. A
  Warning names it and says to set the recorder's clock.
- A recording is older than the 14-day audio period → it stays on the
  recorder, because its audio would expire at once. `odsodctl status`
  names it.
- A recording file is damaged or cannot be read → it stays on the
  recorder, and a Warning names it. The other recordings go on.
- The base has no space left → the transfer stops, and an Error says so.
  Nothing is deleted from the recorder.
- The base is not reachable while the recorder is plugged into the
  laptop → nothing moves. The notification says "Recorder: base not
  reachable. Recordings kept." The recorder is still ejected.

## Acceptance criteria

1. **AC-1** A set-up recorder plugged into its host starts an import
   within 10 s, with no owner action. _Check: manual._
2. **AC-2** 1 h of recording, plugged into the laptop, is on the base
   (115 MB after conversion) in 60 s or less on the home network
   (target; bench confirms).
   _Check: manual._
3. **AC-3** A recording is deleted from the recorder only after the
   base has it on disk. An unplug or a crash at any step loses no
   recording. _Check: system test._
4. **AC-4** The same recording is never imported twice. A second
   plug-in after a crash gives no duplicate line in any transcript.
   _Check: system test._
5. **AC-5** Each transcript line from the recorder has the time it was
   said, within 5 s of the recorder's clock. _Check: system test._
6. **AC-6** A USB disk that is not a set-up recorder is never mounted,
   read or changed. _Check: system test._
7. **AC-7** After an import of 8 h of recording on the base, the live
   transcript of the base's own host lags by 30 s or less (target;
   bench confirms). _Check: manual._
8. **AC-8** A recording with a time in the future, or one that overlaps
   imported audio by more than 2 s, stays on the recorder, and a Warning
   names it. _Check: system test._
9. **AC-9** At the end of an import the recorder is unmounted and
   powered off, and the notification says it is safe to unplug.
   _Check: manual._
10. **AC-10** A day of recorder speech gives a finished transcript with
    no line held for system audio, as the recorder has no system audio.
    _Check: system test._

## Boundaries

### Covered by other PRDs

- The daily transcript and its lines → the `live-transcript` PRD.
- Interaction documents → the `interactions` PRD.
- Tray states and `odsodctl status` in full → the `health-and-control`
  PRD.
- Install of the system rule that lets the daemon mount the recorder →
  the `install-and-upgrade` PRD.

### Not planned

- Changing the recorder's settings (format, clock, sounds). The owner
  sets them on the recorder (ADR-0026).
- Live streaming from the recorder, or Bluetooth. The recorder has only
  USB storage (ADR-0026).
- Speaker names for recorder talks from meeting tabs. A recorder has no
  browser (ADR-0024).
- Import of recorders that are not set up in config (owner decision,
  2026-11-30).
