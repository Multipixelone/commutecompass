# Alarm HA contract v1 (opt-in; not deployed)

This is the relay contract for the infra owner, not production HA configuration.
No activation, infra pin change, notification cadence change, or live-device
verification is implied. The application defaults to `legacy` publication.
The earlier shared calendar/fallback advance revision has recorded offline
validation. That result does **not** validate the explicit manual-snooze extension
below. See [alarm-verification.md](alarm-verification.md#explicit-manual-snoozes)
for the current source checkpoint and pending validator/infra work. The manual
extension requires coordinated HA consumers even though the version stays 1.

## Liveness and audio dead-man fallback

Heartbeat loss on an unrecovered local audio failure is intentional. The daemon
suppresses its heartbeat and latches `audio_failed` so HA's dead-man automation
can send its one critical fallback alert. Healthy HA reads, idle mode, or a
process restart must not resume that heartbeat while the failure remains latched;
only a subsequent successful playback start clears it. Do not decouple heartbeat
from audio health without replacing this fallback trigger in HA. Per-wake playback
acknowledgement is separate from heartbeat and follows successful start only.

## Legacy tomorrow job is a separate publisher

`home_assistant.tomorrow.enabled` controls the legacy `tomorrow` job push to
`home_assistant.tomorrow.service` (normally `script.commute_set_tomorrow_alarm`).
It sends `{"alarm_at": "<NYC ISO datetime>"}` for the earliest prep time; it
**does not** send the v1 `snapshot`/`next_event` payload documented below.

When `alarm.enabled` and `alarm.schedule_contract = "v1"` are also enabled,
the job separately invokes the wake snapshot publisher. Its preflight validation
logs a warning about the two contracts, even when no plans are found. Keep the
legacy service and `alarm.publish_v1_script` distinct and compatible with their
respective payloads, or disable `home_assistant.tomorrow.enabled` if only v1 is
wanted. Selecting v1 does not migrate or disable the legacy push. No payload
migration or live HA automation change is part of this contract.

## Two records, separate authorities

- `input_text.commute_alarm_schedule_v1`: one atomic **published schedule**.
- `sensor.commute_alarm_status`: one atomic **advisory daemon observation**,
  including its locally locked session. Never use status as a control input to
  the daemon or as a replacement for master-off, skip, or desktop dismissal.

A newly published tomorrow schedule does not replace today's active locked
session. A later replan cannot extend that session's deadline. The daemon's
status reports the effective lock, not a copy of the schedule helper.

## Schedule wire format

The versioned script takes `snapshot` (a JSON **string**, not a mapping) and
`next_event` (display-only text). Example service data:

```json
{
  "snapshot": "{\"v\":1,\"id\":\"6b6e9c724ace4c81a350ef144a7ef39b\",\"issued_at\":\"2026-11-04T01:00:00Z\",\"kind\":\"commute\",\"wake_at\":\"2026-11-04T12:23:00Z\",\"deadline_at\":\"2026-11-04T13:00:00Z\",\"next_prep_at\":\"2026-11-04T12:00:00Z\"}",
  "next_event": "Example event"
}
```

The canonical string uses the displayed key order, no separator whitespace,
ASCII JSON, and UTC `Z` datetimes, with six microsecond digits when nonzero.
The publisher confirms the helper contains the **exact string** after the call;
HTTP success alone is not acceptance. Retry the same publication with the same
ID, issue time, and body, rather than generating a new identity per HTTP attempt.

Kinds:

| Kind | Wake | Deadline | Next prep | `snoozes` |
|---|---|---|---|---|
| `commute` | required | required; wake = deadline − configured first lead | optional | absent |
| `manual` | required | required; wake = deadline − N × 600 seconds | optional | required integer N, 0–12 |
| `legacy` | required | null | optional | absent |
| `none` | null | null | null | absent |

`commute` is the existing wire kind for a wake/deadline window, not proof that
an event supplied its anchor. An enabled fallback window uses `commute` too;
there is no new `fallback` kind, field or schema version. A window-disabled
fallback remains `legacy`. Legacy helper publication and v1 snapshot publication
carry identical effective wake/deadline geometry.

`next_prep_at` retains its existing publisher meaning despite the historical
name: it is the next nap-cap instant, not necessarily a plan's raw `prep_at`.
For calendar windows it remains `leave_at - first_alarm_lead_minutes`, **before**
applying `alarm.window.prep_advance_minutes`. The shared advance moves wake and
deadline only. Fallback does not create a synthetic prep cap. Do not subtract a
lead again or use the nap cap to derive wake lights.

### Explicit manual-snooze extension

`alarm wake --leave TIME --snoozes N` selects a per-manual policy, not a global
snooze override. Its v1 kind is `manual`; the only added key is `snoozes`, appended
**after `next_prep_at`**. The seven-key strings for `commute`, `legacy` and `none`
remain byte-for-byte unchanged. An omitted count keeps configured manual behavior
and the existing `commute` wire kind, not `manual` with a null count.

Example for N=3 on an EST date, no nap cap: first 09:30 NYC (14:30 UTC),
final 10:00 NYC (15:00 UTC). [Retire old nonzero policies](#changing-the-manual-interval)
before switching the interval.

```json
{
  "snapshot": "{\"v\":1,\"id\":\"34d3d3db0cba4eedb39eb9986f71d7d7\",\"issued_at\":\"2026-11-08T01:00:00Z\",\"kind\":\"manual\",\"wake_at\":\"2026-11-08T14:30:00Z\",\"deadline_at\":\"2026-11-08T15:00:00Z\",\"next_prep_at\":null,\"snoozes\":3}",
  "next_event": ""
}
```

Validate `deadline_at - wake_at == N * 600 seconds` as elapsed UTC time,
**independently of the configured first lead**. Both instants are required even
for N=0, when they are equal. Reject missing/null counts, booleans, floats,
numeric strings, out-of-range values, wrong geometry and `snoozes` on any other
kind. Keep canonical ordering, timestamp precision, idempotency and the exact
readback requirement. An older v1 consumer rejects `manual`; unchanged version 1
is not evidence of consumer readiness.

The manual final is the requested `--leave` instant, without shared prep advance
or global deadline-lead subtraction. Count limits accepted pre-final stop/snooze
actions; it is not a total-ring limit. Duplicate actions do not spend the count.
Automatic ring timeout is disabled for explicit policies, exhaustion must not
silence audio, and final wins over stop/snooze/timeout. See
[manual timing and lifecycle](alarm-design.md#explicit-manual-snooze-budget)
for late opt-in, persistence and recovery requirements.

### Legacy manual policy helper

The legacy service keeps its existing fields and adds **`manual_snoozes`**:
an integer when an explicit count is selected, otherwise **`""` to clear stale
policy**. Unlike the v1 extension, this adds a field even to ordinary legacy
payloads. This service field is not named `snoozes`; `snoozes` is the field inside
the helper JSON and v1 snapshot. The separate HA integration must store the
selected policy in `alarm.window.manual_policy_entity`, whose application default is
`input_text.commute_manual_wake_policy`, with `max: 255`, restored state and no
resetting `initial`. Required helper value for the same example:

```json
{"wake_at":"2026-11-08T14:30:00Z","deadline_at":"2026-11-08T15:00:00Z","snoozes":3}
```

Use UTC timestamps (`Z` or `+00:00`); the daemon rejects naive or nonzero-offset
policy timestamps. Validate the count, geometry, and **exact pair of wake and
deadline instants** against the authoritative UTC helpers. A matching wake alone
is insufficient; a stale policy must not attach to another deadline. Store an
empty helper string on publications without an explicit count (and accept a
missing service field from older publishers as no explicit policy). This helper
does not make legacy multi-helper writes atomic; offline tests must cover partial
writes, HA restart restoration and stale policy data. The daemon treats empty
string as known clear, but missing/malformed/mismatched policy as unknown.

Older schedules/SQLite/cache records without a count keep configured behavior.
A missing/unknown/invalid legacy policy helper must not invent a count, suppress
a wake or upgrade an unrelated pair to a manual window. Only a valid matching
policy grants the explicit budget; without it the ordinary legacy geometry check
still applies. A previously adopted pending/active policy is cached separately
and must not be erased by an unavailable helper. This compatibility path is
**not** assurance that a newly counted manual request works against old HA scripts.
Provision and test the helper and payload consumer first; v1 never falls back
to this helper.

### Shared calendar/fallback geometry

For enabled windows, the base final is a healthy plan's buffered `leave_at` or
`alarm.fallback_time` on the target NYC logical day. Subtract
`alarm.window.prep_advance_minutes` **once** to obtain the effective final /
`deadline_at`; publish `wake_at = deadline_at - first_alarm_lead_minutes`.
This assumes `deadline_lead_minutes = 0`. Compare calendar and fallback by their
effective finals, not calendar first ring versus an unadvanced fallback clock.
HA derives its ten-minute lights fade from published `wake_at` (or the equivalent
published deadline minus first lead), with **no additional prep advance**.

The canonical advance defaults to 0 (integer 0–1440). The legacy
`calendar_advance_minutes` spelling is accepted as an alias for the same shared
value; conflicting dual keys are rejected. Config output is canonical and
`config set`/`config unset` through either name target the same setting. It is not
`prep.prep_minutes`, which remains route/event preparation time. Manual
`alarm wake --leave X` stays unadvanced (exact final with deadline lead 0 when
count is omitted; exact regardless of that lead with explicit `--snoozes`).
Manual/calendar conflict and `--force` still compare against the calendar's
effective final. Nap caps and window-disabled legacy waking remain unchanged.

With fallback base noon, first lead 60 and deadline lead 0:

| Shared advance | Lights begin | Published first wake | Published final deadline |
|---|---|---|---|
| 0 | 10:50 | 11:00 | 12:00 |
| 15 | 10:35 | 10:45 | 11:45 |

All subtraction/comparison uses elapsed UTC time; retain NYC logical-day
ownership and offset-bearing timestamps through DST. Both enabled fallback and
calendar windows use normal window snoozes, audio and restart recovery. Final
ignores HA stop/snooze and has no timeout; desktop activity is the normal
dismissal, with master-off and explicit skip/clear as escape hatches.

See [the separate infra integration guidance](alarm-design.md#infra-integration-guidance--separate-work-not-executed)
for the optional noon / 15 / 60 / 0 configuration and supplied read-only consumer
inspection. Rolling the application revision and activating configuration are
separate owner work, not performed here.

Only a validated `none` clears a v1 wake. A missing/invalid/unavailable snapshot
or contract selector mismatch means **no new information**, not cancellation,
not a genuine no-events result, and never permission to read legacy wake,
deadline, prep, or the wake portion of a legacy next-alarm sensor. Nap controls,
buttons, skip and master-off remain independent.

The original kinds remain at most 235 characters. With the manual extension the
maximum is **247 characters**: two-digit N plus all four timestamps containing
microseconds. Event titles stay outside the record. The 255-character limit
applies to the actual serialized helper state; do not truncate or spread a record
across helpers. These canonical lengths are acceptance expectations, not a fresh
test result; the validator must cover every kind/null/count combination:

| Kind | `next_prep_at` | Whole-second length | With microseconds |
|---|---|---:|---:|
| `commute` | null | 189 | 210 |
| `commute` | filled | 207 | 235 |
| `manual`, N=0–9 / 10–12 | null | 200 / 201 | 221 / 222 |
| `manual`, N=0–9 / 10–12 | filled | 218 / 219 | 246 / 247 |
| `legacy` | null | 170 | 184 |
| `legacy` | filled | 188 | 209 |
| `none` | null (required) | 150 | 157 |

### HA declarations and versioned script example

The following is a documented example for a Nix-managed HA package. Do not paste
it into a running installation without the infra consumer review and explicit
activation approval. Omit `initial` so helper state restores on HA restart.
The example uses the application default 37-minute first lead (2220 seconds),
not the separately configured 60-minute infra lead. For the 60-minute integration
example, the **`commute`** validator's duration must be 3600 seconds. The
**`manual`** branch always uses N × 600 seconds, never that configured lead.
Change producer and consumer validation together; do not subtract prep advance
in HA. This revised documentation example is not rendered/deployed HA evidence;
its manual branch needs offline native-template/runtime validation.

```yaml
input_text:
  commute_alarm_schedule_v1:
    name: Commute alarm schedule v1
    max: 255

input_select:
  commute_alarm_contract:
    name: Commute alarm contract
    options:
      - legacy
      - v1

script:
  commute_publish_alarm_v1:
    alias: Commute publish alarm v1
    mode: queued
    max: 10
    fields:
      snapshot:
        required: true
        selector:
          text: {}
      next_event:
        required: false
        selector:
          text: {}
    sequence:
      - variables:
          incoming: "{{ snapshot | from_json(none) }}"
          # Keep the raw text nested: HA may native-coerce a bare JSON string.
          current: "{{ {'raw': states('input_text.commute_alarm_schedule_v1')} }}"
      - variables:
          valid: >-
            {% set all = namespace(ok=true) %}
            {% for raw in [snapshot, current.raw] %}
            {% if loop.first or raw not in ['', 'unknown', 'unavailable'] %}
            {% set p = raw | from_json(none) %}
            {% set keys = ['v','id','issued_at','kind','wake_at','deadline_at','next_prep_at'] %}
            {% if p is mapping and p.get('kind') == 'manual' %}
              {% set keys = keys + ['snoozes'] %}
            {% endif %}
            {% set ts = '^\\d{4}-\\d{2}-\\d{2}T([01]\\d|2[0-3]):[0-5]\\d:[0-5]\\d(\\.\\d{6})?Z$' %}
            {% set ns = namespace(ok=p is mapping and raw is string and raw | length <= 255) %}
            {% if ns.ok %}
              {% set ns.ok = p.keys() | list | sort == keys | sort
                 and p.v is integer and p.v == 1
                 and p.id is string and p.id | length == 32
                 and p.id is match('^[0-9a-f]{32}$')
                 and (p.kind in ['commute','legacy','none'] or p.kind == 'manual') %}
              {% for key in ['issued_at','wake_at','deadline_at','next_prep_at'] %}
                {% set value = p.get(key) %}
                {% if value is not none or key == 'issued_at' %}
                  {% if value is not string or value | length not in [20,27]
                        or not value is match(ts) or as_datetime(value, none) is none %}
                    {% set ns.ok = false %}
                  {% endif %}
                {% endif %}
              {% endfor %}
              {% if ns.ok %}
                {% set canonical = dict(v=p.v, id=p.id, issued_at=p.issued_at,
                   kind=p.kind, wake_at=p.wake_at, deadline_at=p.deadline_at,
                   next_prep_at=p.next_prep_at) | to_json
                   | replace(', ', ',') | replace(': ', ':') %}
                {% if p.kind == 'manual' %}
                  {% set canonical = canonical[:-1] ~ ',"snoozes":' ~ (p.snoozes | to_json) ~ '}' %}
                {% endif %}
                {% set ns.ok = raw == canonical and '.000000Z' not in raw %}
              {% endif %}
              {% if p.kind == 'none' %}
                {% set ns.ok = ns.ok and p.wake_at is none and p.deadline_at is none and p.next_prep_at is none %}
              {% elif p.kind == 'legacy' %}
                {% set ns.ok = ns.ok and p.wake_at is not none and p.deadline_at is none %}
              {% elif p.kind == 'manual' %}
                {% if ns.ok and p.wake_at is not none and p.deadline_at is not none
                      and p.snoozes is integer and 0 <= p.snoozes <= 12 %}
                  {% set ns.ok = (as_datetime(p.deadline_at) - as_datetime(p.wake_at)).total_seconds() == p.snoozes * 600 %}
                {% else %}
                  {% set ns.ok = false %}
                {% endif %}
              {% elif p.kind == 'commute' %}
                {% if ns.ok and p.wake_at is not none and p.deadline_at is not none %}
                  {% set ns.ok = (as_datetime(p.deadline_at) - as_datetime(p.wake_at)).total_seconds() == 2220 %}
                {% else %}
                  {% set ns.ok = false %}
                {% endif %}
              {% endif %}
            {% endif %}
            {% set all.ok = all.ok and ns.ok %}
            {% endif %}
            {% endfor %}
            {{ all.ok }}
      - if: "{{ not valid }}"
        then:
          - stop: Invalid alarm schedule v1
            error: true
      - variables:
          old: "{{ current.raw | from_json(none) }}"
      - if: "{{ old is mapping and old.get('id') == incoming.id and current.raw == snapshot }}"
        then:
          - stop: Already committed
      - if: >-
          {{ current.raw not in ['', 'unknown', 'unavailable'] and
             (old is not mapping or old.get('v') != 1 or
              as_datetime(old.get('issued_at'), none) is none or
              old.get('id') == incoming.id or
              as_datetime(incoming.issued_at) <= as_datetime(old.get('issued_at'))) }}
        then:
          - stop: Stale or conflicting alarm publication
            error: true
      # The ONLY authoritative commit. No schedule field was written above.
      - action: input_text.set_value
        target:
          entity_id: input_text.commute_alarm_schedule_v1
        data:
          value: "{{ snapshot }}"
      # Existing compatibility mirror actions may follow here. They are not
      # v1 schedule inputs and their partial failure must not undo this commit.
```

Before the single write, reject malformed field types/unknown fields, invalid
canonical UTC timestamps, bad commute/manual tuples, and overlong payloads. Preserve
microseconds; compare ordering as instants, not lexicographic ISO strings.
Same ID plus exact content is an idempotent success. Same ID/different content,
an older issue time, or different content at equal issue time is a conflict.
The script is queued so check-and-commit invocations do not interleave. Manual
helper editing or another writer would invalidate that single-writer guarantee.
A malformed nonempty previous record requires operator repair, not blind replace.

The old publication script must reject schedule writes while the selector is
`v1`. All HA consumers of wake/deadline/prep (including lights, phone selection,
and fallback eligibility) must branch on this selector and parse the same whole
record; missing v1 state must not cause automatic legacy fallback. Compatibility
mirrors remain for older readers only. Review every consumer before activation.

Crash before the single write leaves the old complete schedule. Crash after it
leaves the new complete schedule even when all compatibility writes are missing.
Do not describe queued multi-helper writes as atomic.

## Status wire format and consumer rules

The daemon optionally POSTs one body to
`/api/states/sensor.commute_alarm_status`. Do not declare a template/helper with
the same entity ID: the REST-created sensor has no YAML declaration and is
recreated by periodic daemon export after HA restart. State is only `idle`,
`ringing`, or `snoozed`; structured data lives in attributes, not the 255-character
state. Enable export explicitly with `[alarm] status_entity =
"sensor.commute_alarm_status"`; the empty default sends no new status traffic.

```json
{
  "state": "ringing",
  "attributes": {
    "schema": 1,
    "revision": 12,
    "travel_mode": "home",
    "observed_at": "2026-11-04T13:01:00Z",
    "session": {
      "id": "34d3d3db0cba4eedb39eb9986f71d7d7",
      "original_at": "2026-11-04T12:23:00Z",
      "kind": "wake",
      "phase": "final",
      "locked_deadline_at": "2026-11-04T13:00:00Z"
    },
    "ring": {
      "id": "6cdd469b45c149368f0ff5eb47591efa",
      "started_at": "2026-11-04T12:58:00Z",
      "playback": "running",
      "checked_at": "2026-11-04T13:01:00Z"
    },
    "audio_failed": false,
    "snooze_until": null,
    "ended": {"wake": null, "nap": null}
  }
}
```

`revision` is a cache-persisted semantic revision, not an HA delivery counter.
`observed_at` is refreshed on every export; `checked_at` is the most recent
local player check. Session ID remains stable over snoozes, earlier deadline
locks, continuous final, and cache recovery. Each logical new ring gets a ring
ID; continuous ringing across L retains its ID and start time. Playback is
`starting`, `running`, `stopped`, or `failed`, never inferred just from mode.
On restart a cached running claim is not reused as current player health.

A terminal entry contains `session_id`, `original_at`, `kind`, `phase`,
`locked_deadline_at`, `ended_at`, and `reason`. `session` is null when idle;
`ended` retains only the latest wake and latest nap. Audio failure is not
completion. Export always builds the latest complete local snapshot rather than
retrying an old body after a newer session begins.

`travel_mode` is an additive schema-1 attribute: `home`, `away`,
`rearm_pending` (back home but awaiting a verified schedule), or `unknown`.
The daemon does not publish the destination or travel generation. A temporary
read failure is not a dismissal. Confirmed travel can end an active wake with
reason `travel_suppressed`; this is not desktop activity.

While `away`, the daemon advances a phone-only session from pending to active
silently. Destination times stay out of home helpers. No home wake audio,
lighting trigger, wake acknowledgement or desktop dismissal. The paired phone
can register, snooze each eligible ring once and confirm dismissal of the
matching protected final. A calendar wake has only that final; the destination
fallback follows the configured window.

Only confirmed master-on and readable travel state authorize a new wake.
Master-off withdraws pending and active wakes. Changing destination or clearing
travel retires the previous generation; late commands stay invalid across
restarts. An offline phone may keep old registrations until a verified pull.
Both home delivery paths wait for fresh publication and matching HA readback;
retained helpers cannot rearm them.

Travel-aware HA consumers need a fresh, valid observation before suppressing
wake fallback or releasing wake lighting for `away` or `rearm_pending`. Only
`away` bypasses the home prep cap for new naps. Missing, stale, future or
unknown status must not disable fallback or bypass the cap. Nap fallback stays
independent. The daemon alone cannot change HA automations or phone alarms.

Status is advisory. Export is attempted once per successful-input poll, after
local transitions and audio actions, with an explicit 0.5-second HTTP timeout
and no immediate retry. A failure does not stop local audio, undo an already
applied authoritative cancellation, clear the active lock, or reset the ramp.

This synchronous request is **not nonblocking**. It can postpone observation of
a control arriving after the current input read until the next poll. The HTTP
timeout bounds network phase/inactivity waits (connect, read, write and pool),
not an absolute end-to-end 0.5-second deadline; DNS/OS scheduling and a peer
trickling response headers prevent a strict wall-clock guarantee. The streaming
response is closed without consuming a body. Under ordinary HA timeout failure,
this adds one short failed request to existing poll/read/reconciliation latency;
there is no status retry loop. Existing audio progression runs independently.
A strict total stop-latency guarantee would require a separate transport/timing
change and is not claimed here.
`ringing` alone is not playback evidence. Only a current matching session and
ring with successful player health can acknowledge playback. Health is process
and worker observation, not proof of human audibility. The existing `alarm status`
CLI remains a legacy-helper diagnostic, not a v1 playback acknowledgement or
an authorization source.

Consumers must reject invalid, future or stale `observed_at` on every use. Use
`max(90 seconds, 3 * poll_seconds)` as the freshness budget; do not use entity
`last_changed`. A final remains valid indefinitely only while observations keep
refreshing within that budget: the L+10 recovery cutoff is not a live-status
expiry. Status never grants permission to press a button or issue a notification
merely because its timestamp is newer than a helper. Do not change existing
fallback cadence as part of this contract.

For actionable ringing UI/notifications require a fresh observation, a non-null
current session and ring, `state == "ringing"`, `ring.playback == "running"`,
and `audio_failed == false`; match the session/ring identity before acting on an
older rendered notification. `ringing` alone is scheduling intent, not player
health. `starting`, `failed`, `stopped`, missing or stale observations are not
evidence of running playback. Snooze is available only in the appropriate
legacy/window phase and subject to any remaining explicit manual budget, never
final. Final dismissal remains local desktop activity
(or independent master-off/skip), not an HA stop button. Advisory status must
never block those independent local safety controls.

The manual **schedule** kind still uses daemon session kind `wake`. The status
schema above does not export an explicit count or remaining budget; the current
published schedule may belong to a different pending session. Do not infer an
active session's remaining snoozes from it, or treat a rendered Snooze button as
permission to bypass the daemon's budget/final gate. Persisted daemon policy and
accepted-control timestamp are local state, not added status fields.

A terminal record applies only to its session ID. A late wake terminal cannot
cancel a newer wake, and a nap start/termination cannot acknowledge a wake.
Keep only latest per-kind terminal snapshots, not a generic event history.

## Migration and invariants

Keep Python and HA in legacy mode by default. The additive Python settings are:

```toml
[alarm]
schedule_contract = "legacy"  # opt in to "v1" only with coordinated HA readiness
schedule_entity = "input_text.commute_alarm_schedule_v1"
contract_entity = "input_select.commute_alarm_contract"
publish_v1_script = "script.commute_publish_alarm_v1"
status_entity = ""  # optional: "sensor.commute_alarm_status"
```

Stage the new helper/script and snapshot, verify exact readback, then coordinate
Python `schedule_contract = "v1"` and selector `v1` while idle and away from an
alarm boundary. Activation
and rollback require separate authorization. Missing entities are not rollback.
No upstream publication or infra pin change is authorized by this implementation.

### Changing the manual interval

**Do not mix revisions.** Neither v1 nor the legacy policy helper carries an
interval or a new version tag. For N > 0, a pair published under the previous
390-second rule fails the 600-second check, and vice versa. N=0 still has
wake = deadline; an omitted count still uses configured timing.

1. With authorization, keep a separate backup alarm and choose an idle period.
   Let active sessions finish. Before switching, identify pending nonzero
   requests and confirm any replacement with the user: the same count now
   starts earlier. Use the **old** stack to retire old intent and publish an
   ordinary schedule (see [`alarm wake --clear`](alarm-design.md#request-and-timing)).
   This changes the live schedule; it does not dismiss an active alarm.
2. Verify that no old nonzero pair remains in the stored v1 snapshot, legacy
   helper or daemon's pending state. The example v1 script validates **both**
   the incoming and stored snapshots: even an expired incompatible record can
   block replacement. If retirement cannot be verified, stop and involve the HA
   owner. Do not bypass validation, delete caches or treat an invalid value as
   a clear.
3. Coordinate the publisher, daemon and HA validators, selection and lighting
   consumers before accepting new counted requests. Reissue any confirmed
   request with the intended date and check the earlier first ring for late
   consent. Verify the selected schedule, exact pair and count, daemon adoption
   and light timing before relying on it. For rollback, retire incompatible
   nonzero policies with the matching stack first, under separate authorization.

For **explicit manual counts**, legacy mode also needs its new helper/payload
consumer; choosing legacy is not a bypass for that requirement. Follow the
[required infra/HA integration checklist](alarm-design.md#required-infraha-integration-for-manual-counts),
including offline validation and seconds-preserving lighting. Keep the existing
fade lead exactly once before the published first ring, including N=0. No extra
prep advance or global deadline lead belongs on a manual pair. A 60-minute gap
alone cannot distinguish N=6 from an ordinary 60-minute window; require the
explicit count and matching pair.

### Ordinary window invariants

For calendar and fallback windows, L is the base final (`Plan.leave_at` or
`alarm.fallback_time`) minus the one shared `alarm.window.prep_advance_minutes`
(default 0). With default first lead 37 and deadline lead 0: lights L−47, first
L−37, final L; with first lead 60: lights L−70, first L−60, final L. HA consumes
published timestamps without another advance. Unlimited 6-minute-30-second window
snoozes cap at L; re-rings use 20%/30-second hold/60-second ramp. Final has no
timeout and ignores HA stop/snooze; desktop dismissal, master-off and explicit
skip/clear retain their existing meaning. Naps remain legacy, as do automatic
wakes when the window is disabled. A continuously live final may ring past L+10;
only restart recovery is cut off there. No overlap precedence, manual force
rule, logical-day ownership or medication behavior is changed.
