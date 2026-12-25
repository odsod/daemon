# What the cleanup LLM adds, for meetings and for dictation

> Point-in-time study (2026-12-24). ADR-0012, ADR-0016 and ADR-0023 hold the
> current design. The data stayed on the owner's hosts and with the two model
> providers the owner approved. This note keeps the method, the numbers and
> the decisions.

## Trigger

- Cleanup (Nemotron 3.5 Bolt E4B, UD-Q4_K_XL) runs on each meeting line and
  each dictation.
- The agent that ingests a meeting into the notes vault is a frontier model.
  It corrects names and terms again, with the whole meeting as context.
- Question: does a meeting need the LLM, and what does dictation need?

## What cleanup does today

- Text rows since 2026-12-04: 17,818, of which 17,327 are `ok`.

  | Result for the line                   | Share |
  | ------------------------------------- | ----- |
  | Same as the source                    | 34.2% |
  | Only punctuation, case or split words | 48.3% |
  | Only deletes words                    | 9.5%  |
  | Changes or adds words                 | 6.8%  |
  | Reply rejected, source kept           | 1.1%  |

- Word changes, random 110 outside the glossary, read by the lead agent:
  about 14 are worse than the source.
- One customer name, correct in 24 source lines, became a better-known company
  name in 13 of them.
- The LLM emptied 176 lines: 59 have no words, 99 are filler sounds, 18 are
  other (sound labels, subtitle credits, a few single words). A filter can drop
  the first two groups.

## Meetings: method

- Four meetings: English with a customer, mostly Swedish and technical, a
  short call, and a far-field recorder in Swedish.
- Each was ingested three times by a fresh Claude Opus 5.6 in its own copy of
  the vault from before the meeting: twice from today's file (`A1`, `A2`) and
  once from Whisper's text only (`B`). `A1` against `A2` shows the normal
  variation.
- `B` keeps the code filters (loops, phantoms, glossary echo) and has no
  `heard:` comments. Each utterance ID is accounted for.
- One fresh Opus 5.6 per meeting judged the three pages blind, with both
  transcripts. Notes that reveal the input were removed from the pages first.
- Gemini Helium listened to the audio of the disputed serious errors.
- Rule, fixed before the runs: drop the LLM if `B` has no more serious errors
  than the worse of `A1` and `A2`, in total and in 3 of 4 meetings, and the
  owner accepts the raw daily transcript.

## Meetings: result

| Errors, four meetings | A1  | A2  | B   |
| --------------------- | --- | --- | --- |
| Serious               | 1   | 1   | 1   |
| Small                 | 6   | 4   | 12  |
| Missing facts         | 18  | 16  | 14  |

- Before the audio check, serious errors were 0, 2 and 1. `B` passes the rule
  with both counts, and in all four meetings.
- `B` had two to three times as many small errors here, but not with a second
  set of judges (see "Corrections at ingest"). Do not rely on it.
- The source file is 38% smaller without the comments (321 kB to 199 kB). The
  ingest does not get cheaper: about 140,000 new input tokens and 15,000
  output tokens per run in both versions.
- Decision: the ingest does not need the LLM. The change waits for the owner's
  view of the raw daily transcript.

## Corrections at ingest

- 2026-12-25, version `C`: raw Whisper text, and the ingest agent also writes a
  list of corrections by utterance ID. A script checks the list and builds a
  corrected transcript. The agent writes the summary from that.
- Same four meetings. Four new blind judges compared `A1`, `B` and `C`:

  | Errors, four meetings | A1  | B   | C   |
  | --------------------- | --- | --- | --- |
  | Serious               | 2   | 2   | 3   |
  | Small                 | 5   | 4   | 2   |
  | Missing facts         | 17  | 10  | 15  |

- Rules, fixed before the runs:
  - Serious errors no more than the worse of `A1` and `B`: failed, 3 against 2.
    None of the three comes from a wrong correction. Two are left-out facts, one
    is a garbled line that `A1` also got wrong.
  - At most 6 small errors: passed.
  - 95 of 100 sampled sure corrections right: passed with 96. Helium marked them
    from the audio, and the lead agent read each mark.
- Result: mixed. Corrections give a better transcript, not a better summary.
- Cost: 27,000 output tokens per run against 15,000 for `B`. The far-field
  recorder took 41,000, with 134 entries.
- The same `B` pages got 12 small errors from the first judges and 4 from the
  second. The judges differ more than the versions do.
- Not measured: the 80 entries marked unsure, and the mishearings that the agent
  left in.

## Full clean transcript at ingest

- 2026-12-25, version `D`: the ingest agent writes the whole transcript again,
  line by line. A script checks that each line is there and makes the agent
  confirm changed numbers and large changes.
- Two meetings: the English one with a customer, and the far-field recorder.
- Reason: the corrections list leaves punctuation alone. Only 12 of its 279
  word fixes were forms that the glossary already had, and one came up in two
  meetings, so context does more than history.
- Rule, fixed before the runs: at least 95 of 100 changed lines have no error
  that the agent put in. Helium marked them from the audio, and the lead agent
  compared each word change with what Helium heard.
- Result: 99 of 100. In 9 lines a mishearing from the raw text is still there.
  More than half of the lines only lost stutters and fillers. About 40 had a
  word replaced, with the one error among them.
- Long lines without punctuation: from 130 to 0, and from 4 to 1.
- Lines with a guess, marked `[?]`: 29 of 376 and 109 of 208. They are not in
  the sample.
- Cost in output tokens, one run each:

  | Meeting            | `B`    | `C`    | `D`    |
  | ------------------ | ------ | ------ | ------ |
  | English, customer  | 15,000 | 19,000 | 29,000 |
  | Far-field recorder | 20,000 | 41,000 | 49,000 |

- Not measured: the summaries written from `D`.

## Clean sentences

- 2026-12-25, version `E`: as `D`, and the agent also drops words with no
  meaning ("like", "so", "you know", "liksom") and false starts, and repairs
  grammar. It must keep doubt, conditions and negations. Same two meetings.
- English meeting: 8,394 words raw, 7,785 in `D`, 7,270 in `E`. The filler
  words on a fixed list go from 615 to 430 to 192.
- Far-field recorder: almost no change. Whisper had already left the fillers
  out.
- Rule: at least 95 of 100 changed lines have no new error. Helium: 98. A
  stricter read by the lead agent adds up to 3 lines with lost or doubtful
  words, so 95 to 98: passed, with little margin.
- A search of all 584 lines for lost doubt, conditions and negations gave 8
  lines. In one, "I think" was lost. The others are false starts, repeats or
  garbled lines.
- Cost: 31,000 output tokens for the English meeting, 65,000 for the far-field
  recorder, one run each.

## Glossary lookup

- Tested as a replacement for the LLM: change each `heard_as` form to its term.
- All lines since 2026-12-04: 2,093 replacements. 1,539 of them turn the
  Swedish word "om" (if) into a term.
- Without that entry, a random 100 of the other 554: 84 better, 16 worse. The
  bar was 95%.
- Decision: no lookup. `heard_as` holds common words ("glad", "way in"), which
  only work as hints to a model that reads the context.

## Dictation: method

- Speech-to-text is Parakeet in all setups. Six cleanup setups, three runs
  each.
- Data so far: 114 English clips of the owner from the meeting microphone, with
  references that Helium wrote from the audio, and the text of 29 stored
  dictations.
- Helium marked each word change better, neutral or worse with the setup
  hidden. The lead agent checked every "worse" and 20 others.
- Rule, fixed before the runs: the first setup in the table with no more
  harmful changes than today's, at most one more wrong glossary term, no
  prompt answered or obeyed, and a maximum under 1 s.

## Dictation: result so far

| Setup                       | WER  | Terms | Better | Worse | p50    | Max     |
| --------------------------- | ---- | ----- | ------ | ----- | ------ | ------- |
| 1. Code filters only        | 6.8% | 26/35 | 0      | 0     | 0 ms   | 1 ms    |
| 2. Filters, glossary lookup | 6.8% | 27/35 | 2      | 1     | 1 ms   | 3 ms    |
| 3. LFM3-1.7B Q8_0, English  | 6.8% | 26/35 | 5      | 3     | 283 ms | 1118 ms |
| 4. Bolt E2B Q4_K_M, English | 4.8% | 27/35 | 86     | 6     | 111 ms | 400 ms  |
| 5. Bolt E4B, English prompt | 6.0% | 27/35 | 116    | 5     | 215 ms | 909 ms  |
| 6. Bolt E4B, today's prompt | 5.0% | 27/35 | 101    | 4     | 212 ms | 884 ms  |

- Better and worse count word changes on clips and stored dictations. WER and
  terms are on the clips only.
- LFM3-1.7B is out: it writes its reasoning into the reply with thinking off,
  so the length guard rejects 43% of its replies, and its maximum is over 1 s.
- An English-only prompt on E4B removes more stutters, but its word error rate
  is higher and it has one more harmful change.
- E2B is twice as fast as E4B with a similar word error rate, but has two more
  harmful changes than today's setup, so it fails the rule.
- Setup 1 passes the rule on this data. The rule counts harm and not lost
  gains: setup 1 also leaves about 100 stutters, repeats and false starts that
  today's setup removes.
- These clips are meeting speech, not dictation, so they do not settle it.
- Owner decision (2026-12-25): dictation keeps the current model and prompt.
  The test below is not planned.

## Open

- 30 new dictations by the owner: 20 read aloud from a fixed text, 10 free.
  They test commands to an agent, numbers, names and self-corrections, and
  they decide the dictation setup.
- The owner's view of one hour of raw and cleaned transcript side by side.

## Limits

- Four meetings show a large difference, not a small one.
- The judges, the references and the marks come from models. The word error
  rates compare setups; they are not true error rates.
- Setup 6 gives the live text for 14 of the 29 stored dictations. The others
  ran under older prompts, so the check against the live service also waits for
  the new dictations.
