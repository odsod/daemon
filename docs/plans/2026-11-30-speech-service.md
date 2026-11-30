# Plan: Speech service

- Status: Done 2026-11-30
- Depends on: [loop-lag check](2026-11-30-loop-lag.md)
- Design: [ADR-0027](../adr/0027-speech-service.md)

## Goal

- Speech components run in the new `speech` service, batch components in
  `pipeline`, and calendar in a oneshot unit started by a timer, as
  ADR-0027 says.

## Steps

1. `services/speech.py` (new, in the form of `services/pipeline.py`):
   `NAME = "speech"`; COMPONENTS segmentation, transcription, cleanup,
   parakeet; PER_HOST segmentation, transcription, cleanup; SATELLITE
   transcription, cleanup. Add it to `services/__init__.py` SERVICES.
2. `services/pipeline.py`: COMPONENTS signals, transcript, interactions,
   publish; PER_HOST transcript, interactions, publish; SATELLITE signals,
   sync. Update its docstring.
3. Calendar: `odsodctl run calendar --once` does one poll and exits. Its
   faults go to `run/health/calendar.json` (`calendar/service.py:111`
   uses `SERVICE`; set it to `"calendar"`). The run does not void the
   file.
4. Install (`components/install/`): `contract.py` SERVICES; a unit
   template for `odsod-daemon-speech.service` (copy of the pipeline unit);
   `odsod-daemon-calendar.timer` and `.service` (copy of the retention
   pair; `OnUnitActiveSec` from `calendar.poll_s`, base only);
   `render.py` file list and `target_wants` (`:84`); `apply.py` restart
   rule (`:255`) so `speech` restarts as `pipeline` does.
5. Health (`components/health/`): `units.py` NAMES; `snapshot.py`
   per-host health files (`:111`) read `speech.json` too; calendar state
   (`:150`) from `calendar.json`; `evaluate.py` service tags.
6. Health writers move to `speech`: `transcription/host.py:53`,
   `parakeet/service.py:21`, `segmentation/runner.py:221`, cleanup if it
   writes one. Fix docstrings that name `pipeline.json` for them.
7. Tests that name `pipeline` for these components: install, health,
   `tests/test_speech.py`, `tests/test_dictation.py`. The fake
   `tests/bin/systemctl` knows the new units.
8. Docs: `AGENTS.md` and `README.md` service lists. ADR-0002, 0004, 0009
   and 0010: one line each that points to ADR-0027 where they list
   services.

## Done when

- `mise run build` passes.
- In a temp root (`ODSOD_DAEMON_ROOT`), `odsodctl run speech` and
  `odsodctl run pipeline` start and run 10 s with no error, and
  `odsodctl run calendar --once` exits 0.
- `odsodctl install` in a temp root renders the speech unit and the
  calendar timer, and `systemctl --user cat` of the target lists them
  (fake systemctl).
- No component runs in two services: a test checks that the component
  sets of `speech` and `pipeline` do not overlap, for both roles.

## Progress log

- 2026-11-30: plan made from ADR-0027.
- 2026-11-30: steps 1-8 done. Speech components run in `speech`, batch
  components in `pipeline`, and the calendar from a timer. Health moved to
  `speech.json` and `calendar.json`. `mise run build` passes. In a temp
  root, `run speech` and `run pipeline` ran 10 s without errors,
  `run calendar --once` exited 0, and install rendered the speech unit and
  the calendar timer with both in the target.
