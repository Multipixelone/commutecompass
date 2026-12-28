<h1 align="center">commutecompass</h1>
<div align="center">

[![Build](https://img.shields.io/github/actions/workflow/status/Multipixelone/commutecompass/ci.yml?style=for-the-badge&logo=github&label=build&color=a6e3a1&labelColor=313244&logoColor=cdd6f4)](https://github.com/Multipixelone/commutecompass/actions)
[![License](https://img.shields.io/github/license/Multipixelone/commutecompass?style=for-the-badge&logo=creativecommons&color=b4befe&labelColor=313244&logoColor=cdd6f4)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12+-fab387?style=for-the-badge&logo=python&labelColor=313244&logoColor=cdd6f4)
![Nix](https://img.shields.io/badge/nix-flakes-89b4fa?style=for-the-badge&logo=nixos&labelColor=313244&logoColor=cdd6f4)

</div>

A self-hosted [Python](https://www.python.org/) service that pulls events from Google Calendar, computes optimal departure times factoring NYC multimodal transit, and pushes daily digests and per-event notifications to Telegram.

> note: vibe coded to high heck and back. this is exclusively for me to have less adhd time blindness :)

See the [OpenSpec behavior map](openspec/README.md) for requirements, scenarios and the Commonplace integration boundary.

## Commands

- [`oauth`](./src/commutecompass/cli.py) — interactive Google Calendar OAuth setup
- [`blocks-calendar create`](./src/commutecompass/today/README.md#create-blocks) — create the separate calendar for flexible blocks, once
- [`init-db`](./src/commutecompass/store.py) — initialize the SQLite schema
- [`refresh`](./src/commutecompass/jobs/morning.py) — after editing Google Calendar directly or through OpenClaw, run `commutecompass refresh` to reconcile this waking day’s plans and reminders without sending a digest. Includes next-day preparation due today. Today reads Google independently every 30 seconds.
- [`morning`](./src/commutecompass/jobs/) — run the morning digest job
- [`poll`](./src/commutecompass/jobs/) — run the per-minute poll loop
- [`tomorrow`](./src/commutecompass/jobs/) — push tomorrow's earliest prep time to the configured HA script (pull-model alarm)
- [`plan`](./src/commutecompass/planner.py) — recalculate one event and save the plan and reminders together. Use `plan next --preview` for a read-only route check. `--from` always previews. Failed replans leave the previous schedule intact.
- [`digest-preview`](./src/commutecompass/cli.py) — print today's digest from cache without sending
- [`status`](./src/commutecompass/cli.py) — show next event, pending pings, and job heartbeats (`--json` for machine output)
- [`adjust EVENT_ID --add-prep N`](./src/commutecompass/cli.py) — shift a plan's prep time by N minutes
- [`snooze`](./src/commutecompass/cli.py) / [`mute`](./src/commutecompass/cli.py) / [`unmute`](./src/commutecompass/cli.py) / [`undo`](./src/commutecompass/cli.py) — adjust or suppress an event's pings
- [`config show`](./src/commutecompass/cli.py) / [`config set KEY VALUE`](./src/commutecompass/cli.py) / [`config unset KEY`](./src/commutecompass/cli.py) / [`config reset`](./src/commutecompass/cli.py) — view or edit allowlisted config fields
- [`geocode-cache`](./src/commutecompass/cli.py) — inspect or clear the geocode cache
- [`mta-alerts`](./src/commutecompass/cli.py) — print current MTA alerts
- [`realtime`](./src/commutecompass/cli.py) — read-only boarding-delay diagnostics for saved plans
- [`test-notify`](./src/commutecompass/notify.py) — emit a test message via the configured notifier
- [`where`](./src/commutecompass/cli.py) — print the latest stored current location
- [`clarify`](./skills/commutecompass/SKILL.md#location-replies) — list unanswered location questions, answer one, or manage saved decisions. Use `clarify answer CODE --remote` for prep without travel or `clarify answer CODE --at "Venue"` to route there. Answers apply once unless you explicitly add `--scope series --confirm` or `--scope always --confirm` (same normalized label across calendars). Use `clarify rules list` to find IDs and revisions for `edit` or `forget`.
  - Recognized remote meeting labels need no answer. For unresolved locations, poll sends a question outside quiet hours; reply `CODE remote` or `CODE at Venue` in the private OpenClaw chat. Questions expire at event start.
  - Alarm planning continues while an answer is pending. Repeated location-only safety warnings are suppressed until a new blocking occurrence, a change in alarm timing, or a recurrence after successful recovery. A successful stdout send confirms relay handoff, not Telegram delivery.
- [`alarm`](./src/commutecompass/cli.py) — wake and nap alarm controls: `publish`, `status`, `wake`, `nap`, `skip`, `on`, `off`, `daemon`
- [`alarm wake --leave HH:MM [--date YYYY-MM-DD] [--force] [--snoozes N]`](./src/commutecompass/cli.py) — persist a single-use NYC wake deadline. Explicit counts (0–12) use 600-second snoozes: `--leave 10:00 --snoozes 3` selects first ring 09:30:00 and final 10:00:00; zero is final-only. Omission preserves configured timing. A past first ring requires explicit `--allow-late`; `--force` only overrides calendar conflicts. `--clear` removes the override and republishes the ordinary schedule (also available through `commutecompass-skill`). See [timing and required HA integration](./docs/alarm-design.md#explicit-manual-snooze-budget) before use.
- [`gtfs-refresh`](./src/commutecompass/cli.py) — download static subway GTFS and rebuild the realtime identity index
- [`bot`](./src/commutecompass/cli.py) — Telegram bot mode (stub)

## Travel mode

Run these commands on the host that serves Today, as the service user and with the same config and state database. Group membership alone does not grant access to the private travel file. On NixOS with the skill wrapper installed:

```sh
commutecompass-skill travel set America/Los_Angeles
commutecompass-skill travel status
# Back home:
commutecompass-skill travel clear
```

For the standalone CLI, use `commutecompass --config /path/to/config.toml travel …`. The override persists across restarts until you clear it. It does not change the host clock, calendar events or home timezone.

Today uses the destination’s 04:00–04:00 waking day on refresh. Calendar appointments keep their original instants. Each appointment blocks only its scheduled start to end, with no preparation or commute buffer. When all calendars are current and complete, gaps count as usable time for recommendations, including after the last appointment or on an empty day. NYC weather, commute reminders and home wake publication pause while away. Cached clients can show the prior schedule until their next successful refresh or its expiry (up to three minutes).

**Away wakes are phone-only.** `travel set` and scheduled `tomorrow` or `alarm publish` refresh the destination plan. Interactive and dry-run publication stay paused. An eligible calendar wake is one protected ring at event start minus `wake_lead_minutes`, with no route. The fallback uses the destination clock and the usual wake window, even if calendars are unavailable.

The wake master must be on. The daemon tracks the paired session silently: no home wake audio or lighting. Check registration on the phone; a successful plan doesn't mean it will ring.

Naps remain separate. For a relative nap, use `alarm nap 30`; `alarm nap --until HH:MM` still uses New York time. The [Home Assistant travel integration](docs/alarm-ha-contract.md#status-wire-format-and-consumer-rules) requires updated automations and fresh daemon status. Without them, Home Assistant can still send critical fallback notifications, start wake lighting, or shorten or reject naps based on the old prep time.

**Check existing phone and Home Assistant alarms yourself.** Changing destinations, clearing travel or turning the master off retires the old session. An offline phone can keep its alarm until the next verified pull.

After clearing travel mode, home wakes on both devices stay paused until CommuteCompass publishes a fresh home schedule and reads matching values back from Home Assistant. A newly calculated fallback wake counts if the calendar is unavailable. Legacy installations must expose readable UTC wake and prep helpers, the applicable deadline helper, and the manual wake policy helper even for ordinary wakes. Missing or mismatched values leave local wakes paused. Run `commutecompass-skill alarm publish` to request one immediately if you use wake alarms.

## Configuration

See [`examples/config.toml`](./examples/) and [`examples/env.example`](./examples/) for the full configuration schema. Architecture and implementation notes live in [`AGENTS.md`](./AGENTS.md).

### Google permissions

`commutecompass oauth` asks for two permissions: view your calendars, and manage calendars that CommuteCompass creates. The second is only for [flexible blocks](./src/commutecompass/today/README.md#create-blocks) and gives no write access to your other calendars.

A token from before flexible blocks keeps working for schedules, reminders and alarms. Sign in again only if you want to create blocks; once is enough. If you decline the second permission, everything except creating blocks works. If you decline the first, the command saves nothing and keeps the current token.

### Calendar priority

Set `priority` on a calendar in your private configuration. The three values are `flexible`, `normal` (the default), and `important`.

```toml
[[calendars]]
id = "work@example.invalid"
name = "Work"
priority = "important"

[[calendars]]
id = "auditions@example.invalid"
name = "Auditions"
priority = "important"
```

Both calendars qualify equally for backup planning. Only the exact calendar ID matters, even for saved trips. Renaming a calendar or changing an event title has no effect. Conflicting priorities for the same ID are invalid. A flexible commitment still reserves time and gets reminders and wake planning as usual. It isn't a flexible block.

### Backup routes

For an important transit trip, the planner can keep up to two alternatives from the same live directions response, including a walk if the provider supplies one. This costs no second route search. It skips duplicate boarding patterns and prefers a different first line, then fewer shared lines. The primary route still wins on its usual score.

A confirmed disruption update can offer one option if the trip still matches, the relevant feeds are current and the option is still reachable with its own buffers. Missing evidence means no suggestion. An offer never switches routes, adds a reminder or gives a second departure time. Routine checks are silent.

### Place notes

Keep destinations as Markdown notes, one per place, in a single folder such as `Places/` in an Obsidian vault. Set `paths.places_dir`, or `services.commutecompass.placesDir` on NixOS. CommuteCompass only reads the folder. The filename is the place's name, and all properties are optional:

```markdown
---
aliases: [Sample Studio, Studio Example]
station: Example Terminal
address: 200 Example St, New York, NY 10001
coordinates: "40.7000, -74.0000"
---
```

- **Destination.** Routing sends one text to Google: `station` if set, else `address`, else `coordinates`. Add `coordinates` even with the others: they allow a rough estimate when Google is unavailable, and tell reminders you have arrived. A note with none of the three is ignored.
- **Matching.** Home Assistant zones come first. Then an exact filename or alias match, then a close one; notes go before `known_venues.yaml` at each step. A filename beats another note's alias. A name claimed twice is ignored for both notes.
- **Arrival.** `entry_minutes` covers getting from the routed endpoint to where you need to be inside. Include the walk from a station if the route ends there, but not a walk already in the directions. `arrival_buffer_minutes` is how early you want to be ready inside. Both default to zero. For a 10:00 event with 5 minutes of entry and 10 minutes early, the route must arrive by 09:45.
- **Preparation.** `prep_minutes` replaces the usual physical preparation time before manual adjustments. Each timing field accepts a whole number from 0 to 240. Invalid fields are ignored individually. Only the winning note supplies timing, never another note at the same address. Check that each calendar's Today `max_prep_lead_seconds` still covers the longest possible lead, including entry, early arrival, travel, buffers and adjusted preparation.
- **Other properties.** `entrance`, `indoor_waiting` and `packing_list` are for Commonplace only. `zone`, `radius` and `within` are ignored here. Your home origin always comes from the private config.
- **Mistakes.** An unusable note is skipped and an unavailable folder means only `known_venues.yaml` is used. Logs give counts, not names or locations.

**When an edit applies.** The next time an event is planned, with no cache to clear. Saved plans do not change by themselves: the morning run updates them, or run `commutecompass-skill refresh` to do it now. Until then Today shows that event's timing as unknown, and its reminders keep the old times. Automatic wake alarms are replanned separately, so one can move first. `poll` replans an event only for a new transit alert, or near departure with Home Assistant enabled, and saves only a significant change. If you remove a note and the place can no longer be found, a refresh keeps the last good plan.

## Real-time delays: capability and limitations

Enable `[realtime].enabled` to query GTFS-RT trip updates. Automatic padding
requires a **fresh, matched, measured departure delay**: independently validated
GTFS trip/service date, route, direction, boarding platform and stop sequence,
plus explicit departure delay/time agreeing with the saved scheduled departure.
Producer observations must be no older than five minutes or more than 60 seconds
ahead of the observation clock. Nearest trains and fuzzy station names cannot
establish this correspondence.

**Normal Directions plans currently lack validated GTFS trip mapping, so
automatic padding is unsupported for those plans** and safely remains zero.
This is not a fully complete automatic-delay feature; no static GTFS ingestion
or LIRR branch mapping is provided. Feed departures can be informational only.

`commutecompass realtime` reports `observed`, `unmatched`, `unavailable`,
`not_applicable`, `cancelled`, or `skipped`. Unknown is not on-time: only an
`observed` measurement can establish zero delay. Fetch/parse failures, including
partial failures, return `EXIT_TRANSIENT` (75), while retaining usable results.
The diagnostic command never changes alarms.

Normal `poll` refreshes enabled realtime before due-ping dispatch for active
saved plans with pending prep/leave pings and `leave_at` from 15 minutes overdue
to 60 minutes ahead. Only increased fresh observed buffers advance alarms;
unknown, failed or smaller observations never postpone them. Updates preserve
pending IDs, retry counts and manual offsets, leave fired pings untouched, and
clamp newly urgent pings to now. Ordinary Directions plans remain unmatched.

Fetching uses a five-second monotonic admission budget per system/feed set,
with at most two attempts per feed and no retry backoff. Each request divides
the smaller of two seconds or the remaining budget across HTTPX timeout phases.
Later feeds are skipped on exhaustion; partial observations and failure status
are retained. This bounds new I/O admission, not slow streaming/parsing wall
time (HTTPX timeouts are phase/inactivity limits). Results cache for 60 seconds.

See [real-time follow-up work](./docs/realtime-followups.md) for proposed next
steps, priorities, and acceptance criteria for the remaining integration gaps.

## Machine-readable trip timing

Run `commutecompass status --json`, or the NixOS-installed
`commutecompass-skill status --json`, to read persisted plans without re-routing.
Each entry in `plans` includes these additive fields alongside `event_id`,
`title`, `start`, `leave_at`, `prep_at`, `error`, and `resolved_source`:

```json
{
  "leave_at": "2026-10-03T13:36:08-04:00",
  "depart_at": "2026-10-03T13:49:08-04:00",
  "travel_minutes": 51.583333333333336,
  "arrive_at": "2026-10-03T14:40:43-04:00",
  "leave_buffer_minutes": 13
}
```

`travel_minutes` is the selected route's door-to-door duration, preserving
fractional minutes. When both route timestamps are known, it is their elapsed
seconds divided by 60; otherwise it uses that alternative's complete provider
leg durations. It includes walking, waiting, transit, and final walking for a
transit trip. It excludes prep and scheduling buffers. An album picker should
use it directly, rather than infer duration from event or alarm times.

`depart_at` and `arrive_at` are the route's door-to-door departure and arrival,
expressed as ISO 8601 timestamps with timezone offsets. For a fresh timed route:

- `arrive_at - depart_at = travel_minutes` (compare elapsed minutes).
- `leave_at = depart_at - leave_buffer_minutes`.
- `prep_at = leave_at - prep_minutes`.

`leave_at` is the earlier buffered alarm, not the route departure. The persisted
`leave_buffer_minutes` is the safety + weather + realtime buffer used when
planning; it excludes prep. The example's route still takes 51m 35s even though
its leave alarm is 13 minutes earlier. Scheduled transit can naturally arrive
before the event; alarms now respect its actual departure instead of working
backwards from event start and potentially missing the selected train.

Unknown route timing is `null`; all three route fields are `null` without a
route. In particular, Google can return a cycling/driving/walking duration
without scheduled timestamps: `travel_minutes` is then available while
`depart_at` and `arrive_at` remain `null`, even with `error: null`. Missing
provider times are never replaced with processing time or event start. Without
a current departure schedule, the alarm uses
`event start - travel duration - scheduling buffer`.

Cached routes still supply approximate duration, but their historical departure
and arrival are suppressed as `null` and never anchor a new alarm. Coarse
fallback estimates retain their estimated timestamps; all fallback timing is
best-effort. Existing plans require no database migration: their buffer is
`null` if not originally persisted, and their saved `leave_at` is unchanged
until normal replanning replaces it. `status` does not repair or re-route old
plans. `plan` and the `plan-event.sh` skill script provide text output only.

## OpenClaw integration

commutecompass ships an [OpenClaw](https://openclaw.ai) skill at [`skills/commutecompass/`](./skills/commutecompass/) so you can interact with it from chat — "what's on for today?", "shift my next event prep 45 min earlier", "set quiet hours to 23:00".

OpenClaw also owns the Telegram bot. Set `[notify].mode = "stdout"` in `config.toml` (the default in `examples/config.toml`) and commutecompass will emit each would-be Telegram message to stdout wrapped in delimiters. Pipe through [`contrib/openclaw-send.sh`](./contrib/openclaw-send.sh) to forward each message to `openclaw message send`:

```cron
0 6 * * *  COMMUTECOMPASS_CONFIG=/etc/commutecompass/config.toml \
           commutecompass morning | \
           OPENCLAW_TARGET=$CHAT_ID /opt/commutecompass/contrib/openclaw-send.sh

* * * * *  COMMUTECOMPASS_CONFIG=/etc/commutecompass/config.toml \
           commutecompass poll | \
           OPENCLAW_TARGET=$CHAT_ID /opt/commutecompass/contrib/openclaw-send.sh
```

Point your OpenClaw instance at `skills/commutecompass/`, and the chat commands are live. The scripts shell out to `commutecompass-skill`, a wrapper the NixOS module installs when `services.commutecompass.skill.users` is set; it sources the secrets env file and points at `/etc/commutecompass/config.toml`, so the calling session needs no preamble. Outside NixOS, ship an equivalent wrapper on PATH. The legacy direct-Telegram path is still available via `[notify].mode = "telegram"` if you'd rather not depend on OpenClaw.

**Skill-user trust boundary:** every user listed in
`services.commutecompass.skill.users` joins the service group and can read the
**entire** `services.commutecompass.environmentFile` (which must be group-readable,
e.g. mode `0440`). This exposes all configured API keys, Telegram bot tokens and
Home Assistant tokens, not merely the credentials needed for a particular skill
command. Add only users trusted with every service secret; the default shared-file
behavior is unchanged.

## Already at the destination

With Home Assistant location enabled, `poll` defers prep and leave reminders
(including their additive HA alarms) while a recent, accurate GPS fix confirms
you are already at the event's resolved destination. This also skips
location-driven replanning and its update message, avoiding a redundant
one-minute estimated commute between shifts at the same venue.

Confirmation requires a fix no older than five minutes (or the configured
location age limit, if shorter), with **distance to destination + GPS accuracy
≤ 100 metres**. Unknown accuracy, stale or untrustworthy timestamps, and
unresolved destinations do not suppress reminders. A short estimated route alone
is not arrival evidence.

Deferred reminders remain pending without changing their deadlines or retry
counts. They become eligible again if you leave or the location evidence expires
before the event starts; once the event starts, obsolete prep/leave reminders
are consumed silently rather than sent late. Morning planning still schedules
reminders normally. This is not an all-notifications mute: daily digests, MTA
service updates, manual queries, and tomorrow/wake-alarm publishing are unchanged.

## Overdue reminders

When prep and departure reminders are both overdue, **leave wins**: the obsolete
prep reminder is retired instead of sending “start getting ready” after “leave
now.” A prep reminder still fires normally when departure is in the future. If a
location replan makes departure immediately due, poll sends the actionable leave
reminder instead of a separate location-update message with the same warning.
Confirmed destination presence still defers travel reminders; leaving makes them
eligible again, with the same leave-wins rule. Failed leave deliveries retain the
existing bounded retry policy.

## Home Assistant alarm

CommuteCompass already pulls live location from Home Assistant when `[home_assistant].enabled = true`. With the optional `[home_assistant.alarm]` block it will *additionally* POST to an HA service every time a `prep` or `leave` ping fires — so HA can wake you up with a real alarm without changing your existing notification channel. The same `HOME_ASSISTANT_TOKEN` is reused; no new env var.

```toml
[home_assistant.alarm]
enabled = true
service = "script.commute_alarm"   # any "domain.service"
kinds   = ["prep", "leave"]        # which ping kinds trigger the alarm

# Optional pass-through merged into the HA service payload
[home_assistant.alarm.extra_data.data.push.sound]
critical = 1
name = "alarm.caf"
```

The recommended pattern is to point `service` at a small HA script you own and chain the loud parts there — iOS does not let third-party apps create real Clock-app alarms programmatically, so something like [Pushcut](https://www.pushcut.io) (its "Notification Server" sustains a custom loud tone until dismissed) plus an HA Companion critical notification fallback is the canonical "wake-from-a-nap" setup. A minimal HA script:

```yaml
script:
  commute_alarm:
    sequence:
      - service: notify.pushcut_my_iphone
        data:
          title: "{{ title }}"
          message: "{{ message }}"
          data:
            sound: "alarm-loop"   # a Pushcut alarm sound
      - service: notify.mobile_app_my_iphone   # belt-and-suspenders critical push
        data:
          title: "{{ title }}"
          message: "{{ message }}"
          data:
            push:
              sound:
                critical: 1
                name: "alarm.caf"
                volume: 1.0
```

CommuteCompass POSTs `{"title": "CommuteCompass", "message": "<ping body>", ...extra_data}` to the configured service. If the call fails, the primary notifier's send is **not** rolled back — the ping is still marked fired and won't repeat next minute.

### Pull-model tomorrow alarm

iOS won't let *any* third party create real Clock-app alarms — only Shortcuts running on-device can. The `commutecompass tomorrow` subcommand bridges that gap without keeping the phone in the loop in real time:

1. CommuteCompass plans tomorrow's events evening-of, picks the earliest `prep_at`, and POSTs it to an HA script.
2. The HA script stores the datetime in an `input_datetime` helper.
3. A daily 21:00 Shortcuts automation on your iPhone (set to "Run Immediately") reads the helper via the HA REST API and creates a Clock-app alarm at that time. No tapping required.

Enable it with:

```toml
[home_assistant.tomorrow]
enabled = true
script  = "script.commute_set_tomorrow_alarm"
```

Drop [`examples/ha/commute_tomorrow_alarm.yaml`](./examples/ha/commute_tomorrow_alarm.yaml) into your HA config (it includes both the `input_datetime` helper and the script, plus the Shortcuts recipe in comments at the bottom). Then schedule `commutecompass tomorrow` to run on an evening systemd timer (e.g. 20:45 NYC); it skips silently when there's nothing on the calendar.

## Development

```bash
nix flake check
nix build .#packages.x86_64-linux.default
```

## Wake & nap alarm

Enable `[alarm].enabled = true` and configure `[home_assistant]` plus
`HOME_ASSISTANT_TOKEN`. With the wake window enabled (the default), compare the
healthy calendar leave deadline with `fallback_time` (default noon, NYC), then
subtract `alarm.window.prep_advance_minutes` once from the selected base final.
First ring is that effective final minus `first_alarm_lead_minutes` (default 37).
The shared advance defaults to 0; `calendar_advance_minutes` remains a legacy
alias for the same setting, separate from `prep.prep_minutes`.

For a noon fallback, advance 15, first lead 60 and deadline lead 0, lights begin
at 10:35, first ring is 10:45 and final is 11:45. Advance 0 gives 10:50 / 11:00 /
noon. HA derives lights from the published pair without another offset. Explicit
manual `--leave X` deadlines stay exact and unadvanced. Prep-only and
window-disabled wakes retain `prep_at - wake_lead_minutes` capped by the fallback
clock. Nap caps remain unadvanced: healthy window plans use `leave_at - first
lead`, otherwise `prep_at - wake lead`. Once today's first wake has passed,
publishing targets the next logical day with a future wake; active windows remain
locked. Planning never replaces today's saved plans.

```console
commutecompass alarm publish --dry-run
commutecompass alarm publish
commutecompass alarm status --json
commutecompass alarm nap 30
commutecompass alarm nap --until 15:30
commutecompass alarm skip
commutecompass alarm on     # or off: HA master switch
commutecompass alarm daemon
```

`alarm publish` writes the wake summary and any manual snooze details to stderr,
leaving stdout for framed OpenClaw notifications.

HA owns nap capping/warnings, skip auto-reset, and the final next-alarm
selection. Provision the helpers, scripts and template sensor described in
[`docs/alarm-design.md`](docs/alarm-design.md): `script.commute_publish_alarm`
accepts `wake_at`, `next_prep_at` (ISO strings, or empty prep), sanitized
`next_event`, and `deadline_at` for enabled windows (including fallback) or bound
manual deadlines; `script.commute_nap` accepts `minutes`; `script.commute_alarm_skip`
skips the current next instant. `sensor.commute_next_alarm` exposes the earliest
future unskipped wake/nap instant and `kind`/`event` attributes. Use timezone-aware
ISO sensor values. Persisted UTC text mirrors preserve wake/nap/skip/cap instants
through DST folds and HA restarts; local datetime helpers are display/legacy only.
Missing/unknown UTC helpers retain the last cached schedule; an explicit epoch-zero
value clears it (and means no cap for prep). Provision the full HA layer before use.
HA's `input_button` stop/snooze states must be last-pressed timestamps. The daemon
writes `idle|ringing|snoozed`, a UTC heartbeat and a per-deadline playback acknowledgement.

The desktop daemon caches the last known alarm, rings even if HA goes down,
ignores alarms more than ten minutes stale at startup, and remembers completed
instants across restarts. It uses a case-insensitive PipeWire sink substring
(default `analog`, deliberately not Snapcast Living Room), saves volume/mute,
unmutes, ramps 30→100% over two minutes, loops a synthesized tone (or `sound`
file), and restores audio when playback ends or on SIGTERM. Naps and legacy wakes
have 6-minute-30-second snoozes (at most twice), a fifteen-minute timeout and HA stop.
Calendar and fallback windows instead use unlimited capped 6-minute-30-second snoozes
before final; final has no timeout and ignores HA stop/snooze. Desktop activity
normally dismisses final; master-off and explicit skip/clear remain escape
hatches. See [the window lifecycle](docs/alarm-design.md#window-lifecycle) for
re-ring and recovery details. Configure `sink` so it matches the intended output;
a missing match is an audio error, never a fallback to another room.

For NixOS set `services.commutecompass.alarm.enable = true`, choose the login
`user`/`group` owning PipeWire, and set `alarm.runtimeDir` to its runtime directory
(default `/run/user/1000`). `alarm.publishTime` defaults to `*:0/15`; tomorrow
and poll replans also publish when enabled. The daemon restarts automatically.
The runtime directory/session must exist (use a persistent login/user session).
Activity-stop uses a dedicated `hypridle` monitor (included in the daemon PATH)
and requires a running Wayland session with idle-notify support. It retries
attachment after login or compositor exit; audio still works while unavailable. Set
`alarm.wayland_display` if automatic socket discovery selects the wrong session;
HA stop remains available for naps/legacy wakes and snoozes a window before
final, but cannot dismiss final. `alarm.stop_on_activity` defaults to true.

The optional [wake socket](docs/alarm-design.md#paired-wake-delivery) lets an
authorized gateway request a shared snooze or explicitly confirmed dismissal
of the matching active final. Ordinary phone Stop is local only. Keep the
Clock backup during verification.

The iPhone/HA layer is configured separately. The integration is maintained in
the infra repository's `modules/iot/commutecompass-alarm.nix`; the legacy
`examples/ha/commute_tomorrow_alarm.yaml` alone is **not** sufficient for it.

On the iPhone, create a Shortcut to read `sensor.commute_next_alarm`, validate
that the time is a future next occurrence, create and verify a Clock alarm
labelled **CommuteCompass**, then delete older owned alarms and write
`input_datetime.commute_alarm_confirmed`. Run it at 21:00, on charger connection,
and after requesting a nap. Phone alarms only follow skip/off or schedule
changes when this Shortcut runs; HA cannot remotely change Clock.

HA warns about a confirmation mismatch only at 23:30 and sends **one critical
alert** if the desktop daemon is offline or reports playback failure. No repeating
notifications. A healthy audio process cannot detect unplugged physical speakers.
See [`docs/alarm-verification.md`](./docs/alarm-verification.md) for activation
and hardware checks. Keep a manual alarm until those checks pass.
