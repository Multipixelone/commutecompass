# Today companion: private reader contract

Use the companion to find a window, assess **one** proposed itinerary, look up a checklist time or read coarse journey context. It has a separate Unix socket. It does not book time, update plans, change prep or alarms, send pings or accept check-ins. [Today, the plan and block creation](../src/commutecompass/today/README.md) stay on the original socket.

The examples are independent synthetic fixtures for a Commonplace reader, not captured responses or evidence of deployment. Short references stand in for opaque values; do not send the examples as live identifiers.

## Access and rollout

- The [Today CLI](../src/commutecompass/today/service.py) leaves the companion off unless given `--companion-socket PATH`. Use a new path distinct from `--socket-path`. This starts **both** outlook and assessment workers and enables anchor lookups. There is no per-reader or assessment-only switch. The [NixOS Today unit](../nix/module.nix) does not pass these flags just because Today is enabled.
- `--evening-hour 20` selects the previous evening's whole hour in New York (17–23, default 20). `--journey-context` separately opts into the journey endpoint and passive Home Assistant (HA) worker; it requires the companion socket. Get explicit authorization for location use and each reader first. Leaving this flag off does not disable other configured HA reads such as alarm evidence.
- Linux and procfs are required. The service user must own the existing parent directory (0700, socket 0600; with `--reader-group`, matching group and directory 0710, socket 0660). Existing entries are not removed on startup. A failed companion bind can take the main listener down during startup. Check the path before changing the running service.
- The CLI shares the reader group with Today. Filesystem permissions are the access check, not a login or route-specific grant. Do not widen that group for a forecast reader: Today can also expose event details and accept block writes. Keep sockets local. Do not proxy publicly, log bodies or retain presence history. Treat even opaque references and windows as private.

**Configuration changes require a restart.** `CompanionPolicy` pins the readable, regular `--config` file at startup. Workers and live reads check the file's identity (device, inode, size, modification and change times), not the meaning of its contents. A replacement, including a symlink switch to a different file, can revoke access even with identical settings. If a check detects a change or cannot verify the file, the service disables the whole companion, clears its publications, queued and prepared assessments and journey evidence, and stops further worker cycles. This does not stop Today itself or guarantee cancellation of a provider call already in progress.

The companion socket can still answer: expect 503 for GET and `unknown` for valid lookups. Restoring even the original file does not undo revocation. Discard reader state, review the configuration and reader authorization, then restart the Today service if access is still approved. Wait for fresh evidence before resuming.

## Wire rules and invalidation

Send one HTTP/1.1 request per connection with `Host: localhost`, an exact path without a query, and no body for GET. For POST use a UTF-8 JSON object with unique keys and one `Content-Length` (1–4,096 bytes); no transfer encoding or `Expect`. Both POSTs are lookups. GET never requests provider work. An assessment can queue background provider reads while returning an unknown result.

The [dispatcher](../src/commutecompass/today/companion_server.py) uses the [Today listener](../src/commutecompass/today/http.py) limits: 8,192 bytes for request line and headers, eight concurrent handlers and a two-second request budget. A saturated or timed-out connection can close without a reply. JSON responses are bounded to 65,536 bytes and marked `Cache-Control: no-store`.

| Response | Reader action |
| --- | --- |
| 200 | Inspect coverage, optional fields or `status`; HTTP success alone is not a positive answer. |
| 400 `invalid_request` | Fix framing, encoding or JSON shape. A valid object with wrong lookup fields can instead yield 200 `unknown`. |
| 404 / 405 | Check the socket, path and method. There is no block or event-detail route here. |
| 503 `unavailable`, disconnect or invalid response | Withhold results. Do not substitute a cached plan, an empty schedule or a negative verdict. |

Times are instants. Send seconds, optional 1–6 fractional digits and `Z` or an explicit `±HH:MM` offset. Compare in UTC. Intervals include the start and exclude the end. Use evidence only from observation until **strictly before** `expires_at`, and never beyond an earlier supporting deadline. A future window or anchor does not extend that lifetime. Re-read before acting. Drop old results on replacement, changed occurrence bounds, restart, waking-day rollover or travel-generation change. Unreadable travel state, travel mode and pending rearm do not support companion evidence, even when Today has a calendar-only schedule. A failed refresh does not renew old evidence.

## Find a window

`GET /v1/outlook` uses a one-minute minimum. `GET /v1/availability/60` uses 60 elapsed minutes (path accepts 1–99999 without leading zeros). Both return the same shape. This 60-minute example shows only the first three of **14** ordered day rows:

```json
{
  "version": 1,
  "forecast_id": "fixture-forecast-a",
  "timezone": "America/New_York",
  "observed_at": "2026-12-21T16:00:00Z",
  "expires_at": "2026-12-21T16:03:00Z",
  "days": [
    {"start_at": "2026-12-21T09:00:00Z", "end_at": "2026-12-22T09:00:00Z",
     "coverage": "partial", "windows": [
       {"start_at": "2026-12-21T16:30:00Z", "end_at": "2026-12-21T17:30:00Z"}
     ]},
    {"start_at": "2026-12-22T09:00:00Z", "end_at": "2026-12-23T09:00:00Z",
     "coverage": "complete", "windows": []},
    {"start_at": "2026-12-23T09:00:00Z", "end_at": "2026-12-24T09:00:00Z",
     "coverage": "unknown", "windows": []}
  ]
}
```

- `partial`: show only returned matches. Even `[]` cannot rule out a match in an unverified period.
- `complete` and `[]`: no qualifying uninterrupted interval in the remaining covered day for this minimum. This does not mean there are no events.
- `unknown`: no verified portion of the remaining day. Show “coverage unavailable”, not “fully booked”. A missing forecast is a 503, not 14 empty days.

[Search](../src/commutecompass/today/outlook.py) splits at local 04:00 from the current waking day through thirteen more. It clips to the read clock, merges overlapping or touching exclusions and returns whole maximal gaps, not fixed slots. An exact elapsed fit qualifies; one second short does not. Never join gaps across exclusions or day boundaries, or assume 24 hours across DST. The same `forecast_id` can yield shorter windows on a later read.

[Collection](../src/commutecompass/today/outlook_collect.py) needs a usable planning snapshot and [attested prep leads](../src/commutecompass/today/README.md#calendar-coverage) for **every** enabled calendar. Lookahead includes prep reaching back from day 15. Protections include:

- Verified effective prep through event end, including nested commitments. For an in-person trip, a supported transit return from the endpoint at event end also protects waiting and travel. An 18:00 release with verified 18:40 return cannot yield an 18:15 home window. A missing return withholds time from release through that waking day's end; do not infer arrival. This is not a general event-to-event route search.
- The collector checks whether successive physical trips are compatible. If the next prep starts before the prior return or the end of an unresolved absence, or a saved route cannot be tied to the configured origin, availability is unknown from that prep through the end of the waking day containing the event's end. An intervening remote event does not establish a return. In the [conflict fixture](../tests/test_outlook.py), an 18:20 departure from home conflicts with an 18:40 return. The forecast withholds dependent windows rather than assuming a direct connection, even if both return routes are individually possible. Independent days can still have matches.
- Ordinary sleep from local midnight to 09:00 on both sides of 04:00. Closing or overnight work and early required wakes can make affected periods unknown rather than certify a replacement sleep schedule. The forecast does not repeat the current wake across future nights.
- All timed overlaps from the configured flexible-block feed, even block 33. This exclusion is for the forecast, not a change to Today usable intervals, alarms or plan revision. A failed calendar page or incomplete enabled block feed can prevent the entire refresh; a localized timing failure can leave other days usable.

No event list, labels, provider IDs, route or return details are in the forecast. Its ID is independent of the Today revision. Collection caps validity at the earliest supporting expiry, 180 seconds from observation or the next 04:00, whichever is first.

## Bind a lookup to an occurrence

Both POST bodies require exactly the illustrated fields. The five common fields are `source`, `version`, `occurrence_id`, `start_at` and `end_at`. Unlike the numeric GET schema version, lookup **`version` is a string**:

| Source | Version to send | Required evidence |
| --- | --- | --- |
| `today` | Current Today/plan `revision` as a decimal string, e.g. `"42"` | Fresh available timeline, complete matching plan and verified source handoff. Use commitment `id` and exact event bounds. The required interval must fit the waking day. Apply the earliest Today, timeline and plan expiry. |
| `outlook` | Exact `forecast_id` | Independently known opaque occurrence and exact event bounds. Both lookups require verified occurrence timing. Anchors need timing coverage from `max(now, anchor_at)` through event end. Assessments need availability coverage from the assessed start through event end, with no unknown span. |

[Outlook](../src/commutecompass/today/outlook.py) separates scheduled timing (`Outlook.timing_covers`) from availability (`Outlook.covers`). Both checks require intervals within the forecast horizon, no earlier than observation. Unknown sleep or travel can rule out an availability claim without invalidating verified checklist timing. These are internal checks, not additional wire fields.

[Binding](../src/commutecompass/today/companion_evidence.py) requires one matching timed occurrence. IDs alone do not survive a move as proof. References accept 1–128 ASCII letters, digits or `_.:-`. Never use a provider ID. **There is no future occurrence discovery endpoint here.** Until an authorized consumer has matching references and bounds, use windows only; do not derive occurrences from gaps. Rebind on replacement instead of replaying an old version.

## Checklist anchors

`POST /v1/anchor` request and a possible 200 response. In this catch-up fixture, a new forecast was observed at `2026-12-22T01:01:00Z`. At `01:02Z` it still covers the occurrence and the remaining interval through event end, so it can return the already-past `01:00Z` anchor:

```json
{
  "source": "outlook", "version": "fixture-forecast-b", "occurrence_id": "fixture-b",
  "start_at": "2026-12-22T16:00:00Z", "end_at": "2026-12-22T17:00:00Z",
  "kind": "evening_before"
}
```

```json
{
  "status": "ok", "source": "outlook", "version": "fixture-forecast-b",
  "occurrence_id": "fixture-b", "start_at": "2026-12-22T16:00:00Z",
  "end_at": "2026-12-22T17:00:00Z", "kind": "evening_before",
  "anchor_at": "2026-12-22T01:00:00Z", "expires_at": "2026-12-22T01:04:00Z"
}
```

[Anchor rules](../src/commutecompass/today/anchors.py):

- `prep` returns verified effective prep; do not add a manual adjustment again. `leave` requires physical departure. On conversion to remote, request updated prep and remove the old leave time.
- `evening_before` requires `outlook`. Use the preceding **civil date** in New York, not the previous waking day or minus 24 hours. For a verified 03:00 EDT start on March 8, 2026, the default anchor is March 7 at 20:00 EST (`2026-03-08T01:00:00Z`). The [consumer fixture](../tests/test_outlook.py) expects that anchor even when uncertain sleep makes the evening `partial` and there is no availability window at 20:00. Never turn an anchor into a free-time claim.
- Require timing coverage from the later of now and the anchor through event end, **in addition to** binding the exact occurrence. A fresh lookup can return a past anchor, including an evening that predates this forecast. Show eligible unfinished items without replaying a notification. Do not reuse an expired reply.
- An ended event, obsolete bounds, cancellation, ambiguous match, expired evidence or missing required coverage gives `{"status":"unknown"}`. Withhold stale timing; unknown is neither cancellation nor completion.

**Commonplace handoff fixtures (consumer policy, not producer storage).** Only timing crosses the socket. No item text, templates, notes, completion records or checklist keys belong in a request.

| Consumer-only input | Expected behavior |
| --- | --- |
| Type supplies keys A and B; place overrides B and adds C; occurrence note hides A and overrides C | Merge by stable key in that order. Show B from place and C from occurrence; do not resurrect A. |
| B is explicitly evening-tagged and still unfinished next morning | Show at the verified evening anchor, then keep visible for that occurrence in the morning. Carry the item, not expired timing. No extra prep, ping or wake change. |
| Same occurrence moves | Discard old anchors, rebind to new bounds and ask before preserving completion. |
| Another recurrence uses the same keys | Start unchecked with its own occurrence and fresh timings. |

## Activity assessment

`POST /v1/assessment` asks about one in-person target, not the best route. Example with synthetic legs prepared at 15:59 UTC, an assessed start at 16:00 UTC and effective work prep 17:00–17:25 UTC:

```json
{
  "source": "today", "version": "42", "occurrence_id": "fixture-01",
  "start_at": "2026-12-21T18:00:00Z", "end_at": "2026-12-21T19:00:00Z",
  "mode": "direct", "origin_id": "fixture-origin", "place_id": "fixture-place",
  "earliest_start": "2026-12-21T16:00:00Z",
  "activity_seconds": [180, {"min": 900, "max": 2700}],
  "transition_seconds": [{"min": 60, "max": 180}, {"min": 120, "max": 120}],
  "prep_seconds": 300
}
```

```json
{
  "status": "ok", "source": "today", "version": "42",
  "expires_at": "2026-12-21T16:00:00Z", "grade": "tight", "reasons": ["tight_warning"],
  "components_seconds": {
    "outbound": 600, "activity": 2880, "transitions": 300, "prep": 300,
    "work_prep": 1500, "entry": 120, "arrival_buffer": 300, "onward": 1200
  }
}
```

**Cost inputs.** Each cost is an integer second count or exactly `{"min": integer, "max": integer}` with `0 ≤ min ≤ max ≤ 86400`. Equal bounds mean fixed. Supply 1–32 activity costs, 0–32 transitions (e.g. a shower), and one explicit extra prep cost. Each list's upper-bound sum must also be at most 86,400. Use `[]` and `0` for none, not missing fields. Charge each maximum once, including when selecting the second route. The example plans for **48 minutes** of activity, not a midpoint. A 15–45 minute task with only 35 usable minutes does not fit. Never silently shorten it.

**Starting point.** For `source: "today"`, both modes return `unknown` if any in-person commitment in the evidence ends at or before the assessed start. Today has no verified return legs. For example, a 16:00 end does not establish a 16:00 departure from the configured origin; waiting longer does not supply that proof either. A prior remote event does not trigger this rule. Outlook assessments use their own coverage and return protections, not an assumption that an event ending means arrival home.

**Modes.** Both legs include waits. The second starts after the activity, transitions, extra prep and any required work prep. Other commitments, even nested ones, can cut the itinerary short. Outlook evidence also carries sleep, blocks and return protections; a Today assessment is not an outlook search.

- `direct` replaces the original commute with `onward` to the target. Preserve adjusted work prep (`leave_at − prep_at`), entry and arrival buffer once; finish by event start.
- `round_trip` returns to the requested origin by adjusted prep. For a second fixture change `mode` to `"round_trip"`, `activity_seconds` to `[1800]` and `transition_seconds` to `[300]`. With two ten-minute legs and the same start and extra prep, expect `tight` / `tight_warning`. Replace the component object with:

```json
{"outbound":600,"activity":1800,"transitions":300,"prep":300,
 "work_prep":0,"entry":0,"arrival_buffer":0,"return":600}
```

[Grading](../src/commutecompass/today/assessment.py) uses elapsed seconds internally. Display the assumptions and verdict, not a countdown, remaining margin or new departure instruction.

| Internal comparison to first applicable limit | Grade | `reasons` |
| --- | --- | --- |
| Overrun | `does_not_fit` | `["protected_interval"]` for an earlier protection, otherwise `["insufficient_time"]` |
| Exact fit to under 5 minutes | `tight` | `["tight_warning"]` — warning, not a recommendation |
| 5 to under 15 minutes | `fits` | `[]` |
| At least 15 minutes | `comfortable` | `[]` |
| Cannot verify | `unknown` | `["unverified_itinerary"]` |

**Unknown fixture.** Change only `origin_id` to `"unsupported"`, omit `prep_seconds`, reverse a range, or send `"41"` against current revision `42`. Each should produce the same 200 body, without components or stale validity:

```json
{"status":"unknown","grade":"unknown","reasons":["unverified_itinerary"]}
```

This is also the cold response. An eligible request can enqueue preparation. Retry the **same** body with bounded backoff while the source is live; there is no pending token or guarantee of a grade. The worker uses the later of `earliest_start` and its clock plus 30 seconds. The grade expires at the earliest of that start, the source expiry and the worker evidence expiry. A new publication can invalidate preparation even if the Today revision stays the same. Use the result immediately, not as a promise through the event.

The [live worker](../src/commutecompass/today/activity_worker.py) needs distinct references: `ORIGIN_ID` for the configured static origin, `venue_id(first_alias)` for a unique matching registry entry, and the occurrence ID. Provision those opaque references privately; this API does not list places. It needs a matching saved plan with verified timing and policy, a configured Maps key and supported fresh transit legs. No approximate or duration-only fallback. **HA enabled in the service config currently prevents live assessment preparation**, regardless of the journey flag. Do not disable HA just to obtain a verdict. A forecast window alone cannot supply a saved plan.

## Journey context

`GET /v1/journey-context` requires separate opt-in. Match numeric `revision` to fresh Today and plan data. Example: scheduled prep and observed home can coexist.

```json
{
  "version": 1, "revision": 7, "expires_at": "2026-12-21T21:33:00Z",
  "scheduled": {"phase":"prep", "commitment_id":"fixture-c01",
                "start_at":"2026-12-21T21:30:00Z", "end_at":"2026-12-21T22:12:00Z"},
  "observed": {"state":"home", "observed_at":"2026-12-21T21:31:00Z"}
}
```

[Schedule and observation](../src/commutecompass/today/journey.py) are independent, optional objects. Do not copy one from a prior response. `scheduled` bounds are phase bounds. `prep` requires one known active prep interval ending at leave or remote start. `between` requires complete coverage, a previous end and a next prep, with nothing active; its ID is the following commitment. Flexible blocks do not affect this phase.

**Observation and omission fixtures:**

- A reliable inside observation followed by a later reliable outside observation for the same zone and still-current plan can replace `observed` with `{"state":"departed_home","observed_at":"2026-12-21T21:32:00Z"}`. This proves zone exit only. An away sample alone, expired prior sample or uncertainty overlapping the boundary cannot prove departure.
- One matching physical destination after scheduled leave and before event end can instead produce the following `observed` object. Match both IDs and the **event** bounds to the current plan; reject old attribution after a move, even under the same ID.

```json
{
  "state":"near_destination", "observed_at":"2026-12-21T22:45:00Z",
  "commitment_id":"fixture-c01", "journey_id":"fixture-j01",
  "start_at":"2026-12-21T23:00:00Z", "end_at":"2026-12-22T00:00:00Z"
}
```

- Two matching destinations do not establish proximity to either one. Missing authorization, future, stale or inaccurate fixes do not establish an observation. Partial coverage cannot establish `between`. With neither fact, a live response can be just `{"version":1,"revision":7,"expires_at":"2026-12-21T22:15:00Z"}`. Disabled endpoint or no live generation: 503, not a presence state.
- No raw fix, tracker identifier, history, readiness, attendance, boarding, in-transit or return claim. Do not infer any from time, reminders, a zone exit, proximity or silence. No manual action is required.

The worker uses authorized HA states and [shared presence checks](../src/commutecompass/presence.py). Accuracy must place the entire uncertainty range strictly inside or outside for a zone decision; destination proximity requires the upper distance bound to be at most 100 m. Observation age is capped by HA's configured maximum and five minutes. Use the original `observed_at`, not fetch time. Expiry is clipped by supporting observations, Today, timeline, plan and upcoming phase boundaries; an exit also depends on the previous inside observation.

## Safe rollout limits

1. Agree on these fixtures with the consumer before enabling the socket. Start with reads only: verify unknown vs empty days, missing branches and current prep/leave. Gate future lookups on a private occurrence handoff and actual coverage. Test both activity modes with synthetic policy and legs before considering live routing. Keep journey context off until readers and HA access are approved.
2. Budget provider traffic even with no readers. [Workers](../src/commutecompass/today/companion.py) run in the Today process. Outlook waits 60 seconds between runs, with a 20-second collection budget, 48 shared pages, up to 96 timing checks and 32 return attempts. Assessment checks for queued work every second (eight pending and eight prepared entries; up to two route lookups per preparation). Journey waits 15 seconds between runs. These are not latency guarantees or hard cancellation of stalled provider calls.
3. Before wider use, verify on the target that replacement, expiry, travel, rearm and provider failure withhold obsolete answers; compare Today and plan output with and without the companion and confirm no scheduling writes or notifications. Do not treat synthetic examples as validation of a live service or consumer.
4. To withdraw journey access, remove `--journey-context` and restart the authorized service. To withdraw the companion, also remove `--companion-socket PATH` and any companion-only hour override, restart and discard reader state. This restarts Today too. No block deletion, calendar change or alarm adjustment is part of rollback.
