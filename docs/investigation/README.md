# Investigations

- One file per investigation of this system: `YYYY-MM-DD-<topic>.md`.
- Holds the trigger, the method, the numbers, the decisions and what stays
  open. Point-in-time: ADRs hold the current design and link here.
- Studies of other projects go in [`../research/`](../research/), not here.

| Investigation                                                                 | Result                                                                   |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| [Transcript quality](2026-12-03-transcript-quality.md) (2026-12-03)           | Loop filter, beam 5 from 3 s, `min_silence_ms` 1500 (ADR-0012)           |
| [Diarization calibration](2026-12-04-diarization-calibration.md) (2026-12-04) | Threshold 0.8 + merge 0.6, prints 0.8, `cluster_vote` (ADR-0028)         |
| [Cleanup value](2026-12-24-cleanup-value.md) (2026-12-24)                     | Meeting ingest does not need the LLM; no glossary lookup; dictation open |
