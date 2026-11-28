# ADR-0025: Calendar

## Status

Proposed

## Date

2026-11-28

## Context

- Today an interaction document gets a title only from a Meet or Teams tab
  (ADR-0014). Talks in a room and phone calls get no title. Teams can show
  only "Microsoft Teams" in the tab. On 2026-11-24..27, 4 of 4 Meet tabs had
  the calendar title, and 1 of 2 Teams tabs had none.
- The owner keeps a work calendar and a personal calendar in Google
  Calendar. Each event has a title, a time range, attendees and often a
  Meet or Teams link.
- Research (2026-11-28, [OpenWhispr](../research/openwhispr.md),
  [voxtype](../research/voxtype.md), Meetily):
  - voxtype reads a secret iCal URL with no auth and matches events on
    time.
  - OpenWhispr uses Google OAuth in about 4,400 lines. When a refresh
    fails, its calendar goes stale with no warning.
  - Meetily has no calendar code yet. Its open pull requests try OAuth,
    an iCal URL and macOS EventKit.
- Google token rules (Google Identity docs, 2026-11-28):
  - An OAuth app in "Testing" status gets refresh tokens that expire after
    7 days.
  - A "Personal mode" app has no 7-day expiry, but needs one Google Cloud
    project for each Google account.
  - A secret iCal address has no token. It works until the owner resets
    it. A Workspace admin can turn it off.
- Owner decisions (2026-11-28):
  - Use the secret iCal addresses of the two calendars.
  - Keep the URLs in KDE Wallet, and read them through the Secret Service
    API.
  - Use maintained Python libraries to keep the code small
    ([ADR-0005](0005-components-and-implementation.md)).

## Decision

### Purpose

- Turn the owner's calendars into a stream of event occurrences.
  interactions uses it to add a title and attendees to a document.
- PRDs: `interactions` (title and attendees, AC-19 to AC-21),
  `health-and-control` (the calendar Warning), `install-and-upgrade`
  AC-11 (secrets).
- The calendar is best effort. A missing, locked or failing calendar never
  stops a document.

### Components

| Component  | Service    | Job                                                       |
| ---------- | ---------- | --------------------------------------------------------- |
| `calendar` | `pipeline` | Fetch each configured iCal feed, write `events/calendar/` |

- It runs on the base only. The calendar belongs to the owner, not to a
  host, so a satellite needs no wallet entry
  ([ADR-0024](0024-base-and-satellites.md)).
- Command: `odsodctl calendar check`. For each source, it prints the
  secret state, the fetch result and the number of events in the next
  24 h. It never prints the URL or an event title.
- `odsodctl status` lists each configured source and its state, read from
  the `calendar-unavailable` fault: it makes no wallet or network call.

### Writes

| Path                                  | Kind     | Owner of the model                      |
| ------------------------------------- | -------- | --------------------------------------- |
| `state/events/calendar/<day>.jsonl`   | Stream   | `components/calendar/contract.py`       |
| `run/health/pipeline.json` (one code) | Document | the pipeline service (`lib/healthfile`) |

One record kind, `event`, one record for each occurrence change:

| Field        | Value                                                                         |
| ------------ | ----------------------------------------------------------------------------- |
| `source`     | The source name from config, such as `work`                                   |
| `uid`        | The iCal `UID`                                                                |
| `occurrence` | The original start of this occurrence (`RECURRENCE-ID`, or `DTSTART`)         |
| `start`      | The start, UTC ISO 8601                                                       |
| `end`        | The end, UTC ISO 8601                                                         |
| `title`      | `SUMMARY`, or an empty string                                                 |
| `attendees`  | Sorted list: each `CN`, or the email when there is no `CN`                    |
| `location`   | `LOCATION`, or null                                                           |
| `conference` | A Meet code (`abc-defg-hij`) or a Teams thread ID found in the event, or null |
| `status`     | `confirmed` or `cancelled`                                                    |

- The component writes a record only when an occurrence is new, has
  changed, or has left the feed while still inside the window. An
  occurrence that left the feed gets `status: "cancelled"`.
- The day file is the UTC day of `ts`, as in every stream (ADR-0003).
- The record never holds the URL.

### Reads

- The Secret Service on the session bus (KDE Wallet on the owner's hosts).
- The iCal feed of each source over HTTPS.
- Its own stream `events/calendar/` for the window, at start, to rebuild
  the last state of each occurrence.
- `config/config.json`, section `calendar`.

### Outside dependencies

- The Secret Service API (`org.freedesktop.secrets`). On KDE Plasma 6,
  `ksecretd` provides it, backed by KDE Wallet.
- Google Calendar's "Secret address in iCal format" for each calendar.
- Libraries:
  - `secretstorage` (over `jeepney`) for the Secret Service;
  - `httpx` for the fetch;
  - `icalendar` to parse;
  - `recurring-ical-events` to expand `RRULE`, `RDATE`, `EXDATE` and
    moved occurrences (`RECURRENCE-ID`) in their time zones.

### Internal design

#### Module layout

| Module        | Job                                                        |
| ------------- | ---------------------------------------------------------- |
| `config.py`   | `CalendarConfig`; `contract.py` re-exports it for control   |
| `contract.py` | `CalendarEvent`, and the config section control reads       |
| `wallet.py`   | Look up one URL by source name; never unlock               |
| `feed.py`     | Pure: iCal bytes and a window to a list of `CalendarEvent` |
| `diff.py`     | Pure: last state and new events to the records to write    |
| `service.py`  | The poll loop, health, and the stream writer               |
| `cli.py`      | `odsodctl calendar check`                                  |

#### Secrets

- Item attributes: `service=odsod-daemon`, `calendar=<source name>`. The
  owner stores each URL by hand:
  `secret-tool store --label="odsod-daemon calendar work" service odsod-daemon calendar work`.
- The component never calls `unlock()`, so it never opens a dialog. A
  locked collection or a missing item skips the source, with the reason
  `locked` or `missing`.
- The lookup runs in a thread (`asyncio.to_thread`), because
  `secretstorage` is blocking.
- The component reads the secret again for each fetch, so a new URL needs
  no restart.

#### Fetch and parse

- One GET for each source every `poll_s` (300 s), with a 30 s timeout. An
  error message names only the URL host, never the path.
- The window goes from `window_back_h` (48 h) before now to
  `window_ahead_h` (24 h) after now.
- `feed.py` keeps only timed occurrences that overlap the window. It drops:
  - all-day events (a `DATE` value, not `DATE-TIME`);
  - events with `TRANSP:TRANSPARENT` (shown as free);
  - events with `STATUS:CANCELLED`;
  - events where the attendee with an email in `owner_emails` has
    `PARTSTAT=DECLINED`.
- `conference`: the first Meet code or Teams thread ID found in
  `X-GOOGLE-CONFERENCE`, `URL`, `LOCATION` or `DESCRIPTION`, after URL
  decoding. The forms are the same as the signals codes
  ([ADR-0014](0014-signals.md) "Meeting detection"): the Meet path code,
  and the Teams thread ID `19:meeting_…@thread.v2`. calendar keeps its own
  two patterns, so it imports no signals code.

#### Matching (in interactions)

interactions does the match, because it knows the interaction range and the
meeting ([ADR-0016](0016-interactions.md)). The rule:

1. Take the last record of each `(source, uid, occurrence)`. Drop
   `cancelled` records and events of `max_event_h` (4 h) or longer.
2. In a meeting: only an event that overlaps the interaction and whose
   `conference` equals the meeting code matches, whatever its overlap. No
   other event matches a meeting: the replay of 2026-11-24..27 matched a
   call inside an all-day event to a private event at the same time.
3. Not in a meeting: the event with the largest overlap with the interaction wins,
   when the overlap is at least 50% of the interaction and at least 5 min.
   A tie goes to the event with the shorter duration.
4. With no winner, the document has no `calendar` block, as today.

### Failure modes

| Failure                                    | What happens                                                                |
| ------------------------------------------ | --------------------------------------------------------------------------- |
| No `calendar.sources` in config            | The component idles. Documents are as before                                |
| Wallet locked (no login, or no PAM unlock) | The source is skipped. No dialog opens                                      |
| Secret item missing                        | The source is skipped                                                       |
| HTTP error, timeout, no network            | The source keeps its last state. The next poll tries again                  |
| A feed that does not parse                 | The source keeps its last state                                             |
| No successful fetch for 1 h                | `calendar-unavailable` (Warning), key = source, with the reason and the fix |
| Base down                                  | Satellite documents wait for the base, as before (ADR-0024)                 |

- Fixes in the fault: "unlock KDE Wallet" (`locked`), the `secret-tool
  store` command (`missing`), and the HTTP status or "check the network"
  (fetch).

### Config

Section `calendar`:

| Field            | Default | Meaning                                                     |
| ---------------- | ------- | ----------------------------------------------------------- |
| `sources`        | `[]`    | List of `{name, owner_emails}`. Empty turns the feature off |
| `poll_s`         | `300`   | Seconds between fetches                                     |
| `window_back_h`  | `48`    | Hours before now to keep                                    |
| `window_ahead_h` | `24`    | Hours after now to keep                                     |
| `unavailable_s`  | `3600`  | Seconds with no fetch before the Warning                    |

- `name` matches `[a-z][a-z0-9-]{0,31}`. `owner_emails` is a list,
  default empty.
- interactions owns the match settings (`calendar_min_overlap`,
  `calendar_min_s`, `calendar_max_event_h`) in its own section.

### Tests

| Test                            | Checks                                                                                                                                | PRD                           |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------- |
| `test_feed.py`                  | Synthetic iCal: a weekly event with `EXDATE` and a moved occurrence, all-day, transparent, declined, Meet and Teams links, time zones | `interactions` AC-19, AC-20   |
| `test_diff.py`                  | New, changed, unchanged, and gone in the window give the right records                                                                |                               |
| `test_wallet.py`                | Locked, missing and found, with a fake collection; no `unlock()` call                                                                 | `install-and-upgrade` AC-11   |
| `test_service.py`               | A fake iCal server (stdlib HTTP): poll, restart rebuild, the 1 h Warning and its clear                                                | `health-and-control` AC-18    |
| `interactions/test_calendar.py` | Overlap edges (49%, 50%), 5 min, the 4 h skip, conference first, generic tab title, no stream                                         | `interactions` AC-19 to AC-21 |
| system test                     | A base and a satellite root with one calendar stream give titled documents for both hosts                                             | `interactions` AC-19          |

- Test data is synthetic. No real event, title, name or URL goes into the
  repo.

## Alternatives considered

### Google Calendar API with OAuth ("Testing" status)

- Gives the full event data and push changes.
- Rejected: refresh tokens expire after 7 days, so the owner must sign in
  again each week. gcalcli users report this.

### Google Calendar API with OAuth ("Personal mode")

- No 7-day expiry, and no verification.
- Rejected: one Google Cloud project for each account, a sign-in flow,
  token storage and a re-auth path. About 2 to 3 times the code of an iCal
  fetch, for the same fields.

### The brain ingest agent reads the calendar through a connector

- No daemon code.
- Rejected: the daemon's own heading and file name stay without a title,
  and each ingest run needs calendar access.

### The desktop calendar store (Evolution Data Server, KDE Akonadi)

- Local, and shared with the desktop calendar app.
- Rejected: the owner does not sync Google Calendar into it, and no
  research app reads it.

### URLs in `config.json`

- Simpler than the Secret Service.
- Rejected: a secret iCal URL gives read access to the whole calendar.
  `config.json` is not a secret file.

## Consequences

- Documents of talks inside a calendar event get the event title and
  attendees. A Meet tab title still wins over the calendar title.
- The daemon reads its first secret. It reads secrets only from the Secret
  Service, and never prompts
  ([ADR-0006](0006-installation.md) "Secrets").
- The daemon makes its first regular call to an outside service: one GET
  for each source every 5 min, from the base only.
- A personal event can title a work talk that happens at the same time.
  The owner can drop the personal source from config.
- A meeting link that is not in the owner's calendar gives no match. On
  2026-11-24..27, 1 of 7 meetings came from an invite outside both
  calendars, and 3 were inside an all-day event.
- A wrong match gives a wrong title. The 50% and 5 min rule and the 4 h
  skip keep long blocks and short overlaps out. The bench replay measures
  it (plan `2026-11-28-calendar`).
