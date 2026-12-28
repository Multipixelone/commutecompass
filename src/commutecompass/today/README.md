# CommuteCompass Today v1

The service is opt-in: set `services.commutecompass.today.enable = true` on the
producer. The socket defaults to `/run/commutecompass/today.sock`; `socketPath`
may select another dedicated `/run/<directory>/<name>.sock`. The service owns
the runtime directory (0700) and the socket (0600). An explicit existing
`readerGroup` enables traversal (0710) and socket access (0660). Grant it only
to trusted readers, and do not reuse the credential-bearing service group.
No TCP listener or implicit alarm job is enabled. The separate
`commutecompass-today` command also accepts `--config`, `--socket-path` and
`--reader-group`; outside systemd, create the owning private directory first.

For availability searches, activity assessments, checklist timing and opt-in
journey context, see the [private companion socket](../../../docs/companion.md).
These are separate reads, not fields in Today or the plan.

### Optional NYC weather advice

To suggest a raincoat or extra layer for scheduled trips, add this table to the service TOML. Omit it to leave advice off.

```toml
[today.weather_advice]
enabled = true
raincoat_probability_pct = 50
layers_below_f = 55
```

The thresholds shown are defaults. A precipitation chance of **at least** 50% triggers the raincoat rule. A rounded apparent temperature **below** 55°F triggers layers. Both can apply. These rules are independent of the planner's `[weather]` departure buffer and never change alarms.

Enabling advice requests a city forecast from [Open-Meteo](https://open-meteo.com/) roughly every 15 minutes using a fixed public NYC point, not your address or calendar. `weather_advice` in Today v1 describes up to eight known in-person trips from scheduled departure to event start. It is not route-specific and makes no assumption about the trip home. Missing hours, expired observations or unknown travel times mean no advice for that window, not a promise of dry weather. The forecast can be reused for at most 30 minutes; the schedule must still be current. `weather_conditions` carries a separate current model estimate and departure-hour samples. Current conditions can survive a missing timeline, but not an expired snapshot or a sample aged 30 minutes.

For `return_weather_advice`, add one private plan per occurrence and reload the Today service configuration at restart. This example uses synthetic UTC times:

```toml
[[today.weather_advice.returns]]
commitment_id = "fixture-c01"
commitment_start_at = "2026-12-21T23:00:00Z"
commitment_end_at = "2026-12-22T04:00:00Z"
start_at = "2026-12-22T04:15:00Z"
end_at = "2026-12-22T05:00:00Z"
```

Use the opaque ID and exact bounds of a confirmed, known in-person commitment in the fresh snapshot. Include explicit offsets. Departure must be within six hours after the event ends, and the trip must take at most six hours. Duplicate, rescheduled, conflicting or unconfirmed plans don't qualify. The journey is never inferred from an event ending. Advice stops when the parent leaves the timeline, including at waking-day rollover.

### Calendar coverage

Add an attestation to the existing service TOML only when the operator can
bound every applicable source's preparation lead (elapsed seconds including
all applicable travel and prep buffers, not just configured prep minutes):

```toml
[today.max_prep_lead_seconds]
"synthetic-calendar" = 7200 # illustrative only; no default
```

Each key must be an enabled calendar ID. Without a bound, that calendar can
supply commitments but not complete coverage. The collector consumes all pages
up to its resource limits and queries through waking-day end plus the attested
lead, so preparation for an event starting after the boundary is not dropped.
Malformed, duplicate or unverified records remove the completeness claim.
Verified cancelled and all-day items are excluded, as in the planner. A verified
empty calendar still needs an attestation. Commitment labels use the current
calendar title, capped at 80 characters and cleaned up for one-line display.
Blank or missing titles are omitted. IDs are opaque and stable; calendar
descriptions and locations are not exported here. Locations and guests are
available only [on request](#event-details-on-request).

Timing prefers the current commute plan and its matching prep/leave reminders
(remote needs only prep), including plans that already account for HA origin,
weather or realtime. One private SQLite snapshot verifies current policy,
occurrence, reminder generation and manual adjustments without rerouting.
This observes scheduled deadlines, not current route health or `planned_at`.
When no plan or reminder history exists, the shared planner can still compute
remote prep or a fresh route from a static origin to a configured venue with
supported inputs. A conflicted, missing or retired generation, approximation,
active adjustment, or failed read can leave timing unknown and coverage partial.

The collector makes calendar and HA reads only in a bounded background process.
It writes nothing; only [creating a block](#create-blocks) does. Credential refresh is in memory; no real OAuth state, SQLite state, caches, HA
helpers, alarms or notifications are written. Planned alarms require a fresh
exact HA selection, coherent with its exact helper, or a fresh v1 schedule with
no ambiguous nap/skip. A successful live legacy read can verify an unchanged
selection without renewing v1 or playback evidence. When the legacy switch is
off, that read may include an informational `alarm.wake_target` for the future
wake helper. It is not an active alarm; `skip_verified: false` means HA
reported `unknown` for the skip helper. Legacy deadlines are omitted.
Playback comes from the independently fresh checked advisory daemon status
when it is already enabled; a heartbeat or ring mode alone is not proof.
Phone remains unknown without independently attributable acknowledgement.

### Flexible blocks

To show time set aside for chosen activities, name one more calendar:

```toml
[today]
blocks_calendar_id = "blocks@example.test"
```

Do not list it under `[[calendars]]`, even disabled: Today refuses to start if the ID is blank or in both places. Showing blocks needs no new permission.

Timed events on it appear as `timeline.flexible_blocks`, each with `id`, `label` (up to 80 characters, or null), `start_at` and `end_at`:

- They overlap the waking day and are sorted by start, then ID. Only the first 32 are kept. All-day and cancelled events are left out.
- Blocks are not commitments. They never change availability, free time, sleep, alarms, journeys, notifications, location questions, `/v1/plan` or `revision`, and `/v1/events/<id>` does not serve them. The same applies in travel mode.
- `[]` means none were found. The field is missing if blocks are not configured, the timeline is unavailable, or the read failed, was incomplete or took longer than four seconds. The rest of Today is unaffected.
- `timeline.expires_at` applies to blocks too. If the block evidence would expire sooner, the field is left out.

### Create blocks

`POST /v1/blocks` adds one block to that calendar. It is the only request that changes anything; every `GET` stays free of side effects.

Set it up once, as the service user with its config and environment. With the NixOS skill wrapper:

1. Run `commutecompass-skill oauth` in a desktop session on the host and allow both permissions. The browser must run on that host.
2. Run `commutecompass-skill blocks-calendar create`. Use `--timezone` if New York is wrong.
3. Put the printed ID in the private config as `today.blocks_calendar_id` and deploy it.
4. Restart `commutecompass-today`.

Until then the route answers 503 and everything else works. Use the calendar the command creates: Google refuses writes to one made by hand. Keep the same OAuth client, since the permission covers only calendars that client created.

The command refuses if an ID is configured or a "Flexible blocks" calendar is in your Google calendar list. After a lost reply, wait a minute and run it again. It cannot detect a calendar that was removed from the list, had both its name and description changed, belongs to another account, or is too new to be listed.

```json
{
  "request_id": "0123456789abcdef0123456789abcdef",
  "title": "Synthetic album",
  "start_at": "2026-12-25T17:00:00Z",
  "end_at": "2026-12-25T17:45:00Z",
  "timezone": "America/New_York"
}
```

- Send exactly these fields as UTF-8 JSON, up to 4,096 bytes, with `Content-Length` and no transfer encoding. The title is one line of up to 200 characters. Times are whole UTC seconds. The start must be within five minutes of the server clock, and the length 5 minutes to 4 hours.
- **200** returns `version`, `id`, `label` (the full title), `start_at`, `end_at` and `timezone`. `id` matches the block's `id` in `/v1/today`.
- **400** `invalid_request`: a field or the framing is wrong. **409** `conflict`: that `request_id` belongs to a different or deleted event. **503** `unavailable`: not set up, over a limit, or Google did not confirm it.
- A 503 can hide a success. Retry with the same `request_id`; it never makes a second block.
- The reply comes within 9.5 seconds of connecting, so wait at least 10. Reads keep their two-second limit.
- Limits apply across all callers: two writes at once, 20 new blocks and 60 attempts in any hour. Retries of an existing block count only as attempts. Restarting the service resets the hourly counts.
- A new block asks Today to read again early, at least 10 seconds after the previous read began. The reply does not wait for it.

**Access.** The socket does not authenticate callers. The service user and every member of `readerGroup` can create blocks. They cannot edit or delete events or write to another calendar through it.

### Event details on request

`GET /v1/events/<id>` on the same socket returns private details of one event, using a commitment `id` from `/v1/today` or `/v1/plan`. Event details may be forwarded to the user's own devices over an authorized channel. [`event.schema.json`](event.schema.json) defines the document:

```json
{
  "version": 1,
  "source": "commutecompass",
  "id": "0f4c1a4e5b0d3c7b9a8f6e5d4c3b2a190f4c1a4e5b0d3c7b9a8f6e5d4c3b2a19",
  "observed_at": "2026-12-21T16:42:00Z",
  "expires_at": "2026-12-21T16:45:00Z",
  "location": "200 Example St",
  "calendar_link": "https://www.google.com/calendar/event?eid=c3ludGhldGlj",
  "guests": [
    {"email": "guest@example.com", "name": "Sample Guest", "response_status": "accepted"}
  ],
  "series_id": "5d41402abc4b2a76b9719d911017c5925d41402abc4b2a76b9719d911017c592",
  "calendar_name": "Sample Calendar",
  "description": "Bring the sample notes.\n- Review the agenda"
}
```

- `series_id` is the same for every session of a recurring event on one calendar, including moved or edited sessions, and null for a one-off event. It does not contain Google's ID. Changing "this and following events" in Google can start a new series.
- `calendar_name` is the configured name, up to 100 characters.
- `description` is plain text, up to 2,000 characters. It can be shortened or null if a collection holds an unusually large amount of text or cleaning it takes more than three seconds, and `location` can then be null too.
- **Meeting access details are removed from `description` and `location` on a best-effort basis.** This covers join links, meeting IDs, passcodes and dial-in details. Lines that might hold a credential are dropped whole, so ordinary text is sometimes lost, including an email address whose name part is a number of nine or more digits. An unusually written code can remain. Treat both fields as private. Planning still uses the original location.
- `location` is otherwise the calendar's own text, up to 1,000 characters. `calendar_link` is null unless it is an https Google Calendar event URL. Guest `name` and `response_status` can be null.
- `guests` leaves out rooms, calendars and you, and stops at 50 without saying so. You are recognized by Google's `self` marker, by the ID of an enabled calendar you own, and by addresses marked `self` on such a calendar, which also covers one configured as `primary`. Your address can still appear on another calendar's events if your main calendar is not enabled, if it is configured as `primary` and has no marked event in the current window, or if you were invited at an address not seen there. If someone gave you owner access to their own calendar, they are left out too.
- **404** means every calendar was fully read and no current event has that ID. **503** means it cannot tell: details are missing or expired, or a calendar was only partly read. If any enabled calendar could not be read at all, every event returns 503, because your own address may be unknown and could be listed as a guest. One unusable item does not have that effect: known events are still served. Retry after a 503.
- Details come from the calendar pages already fetched for Today and last at most three minutes. A request never contacts Google. They pass from the collector in anonymous memory, never a file, and are not in the other endpoints, logs or errors.

**Access.** Anyone who can open the socket can read these details: the service user and, if set, every member of `readerGroup`. Check who is in that group before upgrading; it previously exposed only titles and times. Each consumer forwards the fields its feature uses. Do not log event details, keep them past `expires_at`, or send them to third parties.

### Travel mode

The service reads the local travel state (`commutecompass.travel.read_travel`)
before each refresh, and every 2 seconds between refreshes. While traveling, Today v1 uses the travel
zone for `timezone` and the local 04:00 waking day. It reads only calendars:
there are no HA alarm reads, venue or planning lookups, prep-lead lookahead, or NYC
weather. Each commitment blocks exactly `[start_at, end_at)`. Travel mode uses
v1’s no-departure timing shape (`mode: "remote"`, `prep_at == start_at`, no
`leave_at` value) regardless of location. Complete calendars yield usable gaps
and a trailing interval up to local 04:00 when time remains. A failed calendar
still prevents publication of usable time. Planned alarms are also not read after a
return home until the fresh wake is published (rearm pending).
Before serving a cached snapshot, Today checks the current travel state with a
bounded local read; it makes no upstream requests. If the state changed or is
unreadable or invalid, Today discards the cached snapshot and returns HTTP 503
until a fresh snapshot can be published. Evidence from an older generation is
never published.

## Sleep opportunity (display only)

`[today] sleep_goal_minutes = 480` is the default preference, configurable as
an integer from 1 to 1440. It does not change wake scheduling or snoozes.
For a fresh scheduled wake within 26 hours and a fresh available or partial
timeline, `sleep_opportunity` describes the part of that goal still possible
before the **first** alarm, starting no earlier than now or the end of known
conflicting commitments. A zero-length window is omitted. Apply the root,
timeline and plan deadlines on every read. `limited: true` means an upper
bound: coverage may be incomplete, the wake may lie beyond the covered day,
or the time of returning home may be unknown. No history or actual sleep is
inferred.

`alarm.planned.final_alarm_at`, when available, is a scheduled final ring,
not the raw deadline or proof of playback. `alarm.day_anchor` identifies a
scheduled wake from fresh daemon evidence, not a person's actual wake time.
Neither field moves the 04:00 planning boundary.

On a fully covered day, `timeline.trailing_interval` starts after the latest
commitment ends (at day start on an empty day). It stops at the ideal sleep
time if earlier than 04:00, otherwise at the waking-day boundary. No interval
is published if it would be empty or negative. This is calendar availability,
not confirmation that someone has arrived home.

## Synthetic Python API

The service validates against its own copy of Commonplace
`contracts/commutecompass/v1/today.schema.json`, pinned by SHA-256 in `schema.py`. This copy also
checks `flexible_blocks`; Commonplace checks that field separately. Tests can use `today.schema.document_validator()` or supply their
own trusted validator. Importing the package starts no service.

```python
import json
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator

from commutecompass.today import Commitment, SnapshotStore, SourceObservation, TodayServer, waking_day

# Pass the pinned Commonplace today.schema.json as argv[1].
schema_path = Path(sys.argv[1])
schema = json.loads(schema_path.read_text(encoding="utf-8"))
validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


class Clock:
    now = at("2026-12-21T16:42:00Z")

    def __call__(self) -> datetime:
        return self.now


clock = Clock()  # In a test, assign a different UTC instant to clock.now to advance.
zone = "America/New_York"
shift = Commitment(
    "synthetic-shift", at("2026-12-21T23:00:00Z"), at("2026-12-22T04:00:00Z"),
    label="Sample shift", mode="in_person", prep_at=at("2026-12-21T21:30:00Z"),
    leave_at=at("2026-12-21T22:12:00Z"),
)
source = SourceObservation(
    "synthetic-calendar", clock.now, at("2026-12-21T16:45:00Z"),
    commitments=(shift,), covered_day=waking_day(clock.now, zone),
)
store = SnapshotStore(clock, validate_document=validator.validate)
with TemporaryDirectory() as run_dir:
    socket_path = Path(run_dir) / "today.sock"
    with TodayServer(socket_path, store):
        # GET initially returns 503 without attempting a fetch.
        published = store.publish(zone, (source,))
        # Query GET /v1/today on socket_path with curl or a Unix-socket HTTP client.
        # published.body is immutable JSON bytes; published.expires_at is UTC.
    # The server stopped and removed its own socket, leaving run_dir intact.
```

- `waking_day(now, zone)` returns UTC bounds for the half-open local 04:00
  interval; `project_today(now, zone, sources)` returns a fresh document without
  reading a clock or a source. Every injected date-time must be aware. Input
  occurrence IDs must already be opaque and stable, and optional labels must
  be safe for display (never raw provider IDs, addresses or descriptions).
- Supply one `SourceObservation` per configured source, including an explicit
  `(source_id, None, None)` record for a missing or failed source. A fresh record
  with `covered_day=None` is explicitly incomplete. Only set `covered_day` if
  the evidence covers all event and preparation overlaps for those bounds,
  including preparation for events later than the day. The observation expiry
  must account for the earliest expiry of evidence it relies on. A complete,
  fresh observation of an empty source can yield an available empty timeline;
  no inputs or all failed/expired inputs yield an unavailable timeline.
- `SnapshotStore.publish` reads the supplied UTC clock and atomically installs
  bytes plus metadata only after validating. A failure raises and leaves the
  previous publication untouched. The clock should be fast and thread-safe.
  `read()` applies the root half-open freshness range; branch expiry remains
  in the bytes for the reader to apply independently. An equal-timestamp
  repeat is accepted only when its bytes and metadata are identical. Pass
  `alarm=AlarmEvidence(...)` to project or publish independent synthetic
  `PlannedObservation`, `PhoneObservation` and `PlaybackObservation` inputs.
- Linux only for the socket server (requires `/proc/self/fd`). The parent must
  already exist, be owned by the serving user and be mode 0700 (0710 with
  explicit `reader_gid` and matching group). No startup unlink or TCP. The HTTP server closes after one request;
  saturated connections and connections that run past the absolute deadline
  are closed without waiting. `start()`/`close()` are available instead of the
  context manager. Use a new instance to simulate a restart.
