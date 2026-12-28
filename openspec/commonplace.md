# Commonplace integration: current boundary and proposals

The original comparison paired CommuteCompass `d1199e8` with Commonplace `c92029f`. The timing and refresh notes below reflect the producer changes through `3304f6b`, not a new consumer review or a deployment check. Paths marked **Commonplace** are relative to its `.commonplace/` project. The proposals below come from consumer design documents, not active CommuteCompass OpenSpec changes.

## Who decides what?

CommuteCompass owns occurrence identity, location resolution, journeys, preparation, usable time and alarms. Commonplace owns presentation, writing and invitations. It can supply [place notes](specs/location-resolution/spec.md) as definitions; CommuteCompass reads them without modifying the vault. Neither the vault nor the client needs the planner's private origin configuration.

The [Today service](specs/today-service/spec.md) exposes a permission-restricted Unix socket. In the original Commonplace comparison, the private gateway read the producer and the Firefox surface read a local cache. The phone does not need access to planner storage. Reading the socket does not run a new planning job.

| Producer interface | Consumer consequence |
| --- | --- |
| `GET /v1/today` | Use fresh evidence for current availability. The producer [schema](../src/commutecompass/today/today.schema.json) includes flexible blocks; the original comparison recorded separate validation in Commonplace. |
| `GET /v1/plan` | Replace the waking-day plan as a unit. Match the scheduling revision before combining it with Today and check each response's expiry independently. A usable plan after a disconnect does not prove the user is free now. |
| `GET /v1/events/<id>` | Fetch private cached details separately for an authorized event-note request. Keep details out of synced Today and the phone API. Preserve user-authored note fields. |
| `POST /v1/blocks` | Check fit before requesting creation; the producer does not decide whether the activity fits. Only the [dedicated blocks calendar](specs/calendar-blocks/spec.md) is writable here. There is no socket edit or delete operation. A block is not a new commitment. |

For example, if Today advances while a client still has yesterday's plan, the client cannot attach a journey from that plan to a new commitment. Even a matching revision cannot make expired evidence current.

### Reading timing and expiry

Use the published `prep_at`, not a default countdown. It can include a manual adjustment verified against the occurrence, saved plan and reminders. Outside travel mode, when Home Assistant is enabled, even a label like `Zoom` can name a physical zone. For an automatic remote classification with a nonempty location, a matching zone or an unverifiable zone list leaves timing unknown. An explicit remote answer does not need that check. A partial timeline can show commitments but offers no usable intervals.

If the worker returns no result and the travel context is unchanged, the service publishes nothing. It neither infers cancellations nor advances the revision. The previous Today document expires 180 seconds after its root `observed_at` or at the waking-day boundary, whichever comes first. Its timeline can expire sooner. The unchanged plan can still describe scheduled trips until its own expiry at local 04:00. By contrast, a completed collection that reports lost coverage can replace the plan and advance the revision.

**Local evidence:** [socket request handling](../src/commutecompass/today/http.py), [plan and revision state](../src/commutecompass/today/plan.py), [publication](../src/commutecompass/today/snapshot.py), [timing checks](../src/commutecompass/today/planning.py), [collection](../src/commutecompass/today/service.py), [producer contract](../src/commutecompass/today/README.md), [venue matching](../src/commutecompass/venues.py).

**Producer tests:** [adjusted preparation](../tests/test_plan_reminder_consistency.py), [remote labels and zones](../tests/test_today_remote_policy.py), [failed collection](../tests/test_today_collection_failure.py), [revision and expiry](../tests/test_today_plan.py).

**Commonplace:** `openspec/specs/{commutecompass-integration,service-operations,firefox-today,event-notes,flexible-blocks,places}/spec.md`, `contracts/commutecompass/v1/day-plan.md`, `docs/adr/0011-private-event-details-on-request.md`.

## Proposed upstream changes, not current guarantees

| Proposal | What is missing from the current handoff |
| --- | --- |
| 14-day outlook and duration-based availability search | A waking-day plan does not answer which future windows can fit an activity of a given length. |
| Schedule history, linked journeys and arrival statistics | A replaceable plan and a revision counter are not a historical record of what happened. Planned arrival is not observed arrival. |
| Activity feasibility | The consumer wants an assessment of whether an activity fits, beyond displaying available intervals. No new producer decision is assumed here. |
| Departure and arrival evidence | Commonplace proposes an optional `journey_evidence` assessment from CommuteCompass, matched to both commitment and journey in the same revision. Unsupported, unauthorized, ambiguous or stale evidence is omitted, not inferred from the clock. An ETA has its own expiry and never proves arrival. No location trace is requested. |

**Commonplace:** `docs/ios-handoff.md` (CommuteCompass scope), `contracts/ios/v1/README.md` (future availability and journey evidence), `contracts/private-api/v1/README.md` (Proposed journey evidence).

## Decisions still open across repositories

- **Ordering after recovery:** the producer supports persistent revision state via `--revision-state`, but the [bundled NixOS module](../nix/module.nix) omits it. With that invocation, revisions and same-day cancellations reset on restart. How should the gateway and producer restore backups without accepting older schedules as newer ones?
- **Shorter plan lifetimes:** the producer caps expiry at the waking-day boundary. Which conditions should force an earlier cutoff for disconnected clients?

**Commonplace:** `contracts/commutecompass/v1/day-plan.md` and `contracts/private-api/v1/README.md`. The older `contracts/commutecompass/v1/producer.md` is a design brief; use the current producer code and tests to determine what exists.
