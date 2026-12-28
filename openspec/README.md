# CommuteCompass behavior map

The specs describe the package in this checkout, not the state of a particular deployment. The original `d1199e8` snapshot has been reconciled with the scheduling, transit, notification and Today fixes through `3304f6b` and the subsequent CLI failure-reporting and configuration changes. Each requirement has scenarios and each spec ends with source and test references. Start with the workflow that owns the decision you want to change.

## From calendar event to reminder

1. [Calendar input](specs/calendar-input/spec.md) determines which events enter planning and how credentials are refreshed.
2. [Location resolution](specs/location-resolution/spec.md) interprets the event location. [Location clarification](specs/location-clarification/spec.md) covers cases that need an answer from the user.
3. [Commute planning](specs/commute-planning/spec.md) computes a route and the times to prepare and leave. [Realtime transit](specs/realtime-transit/spec.md) explains when live evidence can be associated with a leg.
4. [Schedule dispatch](specs/schedule-dispatch/spec.md) owns persisted plans, replanning and the decision to send a ping. [Notification delivery](specs/notification-delivery/spec.md) owns the message and its transport.

## Other consumers of the schedule

- **Home Assistant:** [Wake planning](specs/wake-planning/spec.md) selects a wake target. [Alarm control](specs/alarm-control/spec.md) covers what happens when the alarm runs, including manual intervention and recovery.
- **Commonplace:** [Today service](specs/today-service/spec.md) describes the snapshot, plan and private event details. Today reads calendar data independently of reminder dispatch. [Calendar blocks](specs/calendar-blocks/spec.md) describes the separate writable calendar. A flexible block can appear in Today without becoming a commitment or triggering an alarm.

## Running the package

- [Operator interface](specs/operator-interface/spec.md): CLI, configuration and OpenClaw integration.
- [Deployment](specs/deployment/spec.md): packaging, services, permissions and operational checks.

For cross-repository changes, see the [Commonplace integration notes](commonplace.md). Those notes distinguish consumer proposals from current producer guarantees. New behavior belongs in `changes/` until adopted; this baseline does not approve any proposals.
