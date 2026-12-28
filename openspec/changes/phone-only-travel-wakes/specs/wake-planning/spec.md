# Spec Delta

## MODIFIED Requirements

### Requirement: Planning days and elapsed time
The planner SHALL assign an event by its start to the half-open planning day in `America/New_York` at home or the explicit destination zone while traveling [04:00, next 04:00). It SHALL choose among wakes by civil morning, and SHALL compare instants and subtract leads in elapsed UTC time. Moving a first ring across midnight or 04:00 SHALL NOT change which day owns the event or fallback.

#### Scenario: Fallback clock is before the boundary
- **WHEN** the configured fallback is 03:30
- **THEN** the planning day beginning at 04:00 uses 03:30 on the following civil date
- **AND** that fallback competes with calendar wakes for that same civil morning, including events starting at or after 04:00

#### Scenario: Early event belongs to the preceding planning day
- **WHEN** a future event starts at 03:00 and the previous planning day's fallback has elapsed
- **THEN** the event is owned by the preceding planning day
- **THEN** its wake remains eligible for the upcoming civil morning

#### Scenario: Window crosses a daylight-saving transition
- **WHEN** a wake window spans a skipped or repeated local hour
- **THEN** the first ring precedes the final deadline by the configured number of elapsed minutes

#### Scenario: Multi-day event overlaps later days
- **WHEN** the calendar returns an already-started event for a later planning day
- **THEN** that event does not anchor or block the later day's wake

### Requirement: Automatic wake geometry
For home planning with the wake window enabled, the planner SHALL derive a calendar final deadline from a healthy plan's buffered `leave_at`, or a fallback final deadline from `alarm.fallback_time`. It SHALL subtract `prep_advance_minutes` once to obtain the published final, then subtract `first_alarm_lead_minutes` to obtain the first ring. Route departure time SHALL NOT anchor the window.

#### Scenario: Calendar window
- **WHEN** a healthy plan has a `leave_at`
- **THEN** the published final is `leave_at` minus the shared advance
- **THEN** the first ring is that final minus the first-alarm lead

#### Scenario: Empty day
- **WHEN** planning succeeds and no event supplies an earlier wake
- **THEN** the fallback time is the base final deadline, not the first ring

#### Scenario: Calendar and fallback windows compete
- **WHEN** both windows exist for one civil morning
- **THEN** the window with the earlier effective final is selected

#### Scenario: Plan without a leave time
- **WHEN** a healthy plan has `prep_at` but no `leave_at`
- **THEN** its wake is `prep_at` minus `wake_lead_minutes`, with no window deadline or shared advance

#### Scenario: Window disabled
- **WHEN** the wake window is disabled
- **THEN** the wake is the earlier of the first prep time minus `wake_lead_minutes` and the fallback time
- **THEN** no window deadline or shared advance applies

### Requirement: Travel suppression and rearm
Home wake publication SHALL be withheld while travel mode is active or its state is unreadable. During confirmed travel, automatic planning SHALL use destination-local calendar and fallback times for the paired phone alone. Unreadable travel state SHALL NOT authorize new wakes on either path. Returning home SHALL leave wakes disarmed until a newly computed, non-retained wake is published and confirmed by HA readback.

#### Scenario: Travel begins during planning
- **WHEN** the travel generation changes after computation starts
- **THEN** the computed wake is not published

#### Scenario: Legacy rearm
- **WHEN** rearm is pending and the legacy script returns HTTP success
- **THEN** wakes rearm only if the UTC wake, nap-cap and applicable final helpers and the manual policy match the publication

#### Scenario: Fallback after return
- **WHEN** calendar planning fails after return but a newly computed fallback is published and confirmed
- **THEN** wakes can rearm without reusing a pre-travel publication

#### Scenario: Older publication finishes late
- **WHEN** a publication from an earlier travel generation attempts to rearm
- **THEN** the current rearm state remains pending

#### Scenario: Overdue reminders on return
- **WHEN** travel mode is cleared
- **THEN** overdue pings are consumed without sending and future pings remain
- **THEN** travel mode stays active if that cleanup fails

#### Scenario: Destination calendar wake
- **WHEN** an eligible event has no travel buffer and its destination-local wake precedes the fallback
- **THEN** use the event start as preparation time, subtract the configured wake lead once and deliver a single protected final for this no-departure wake
- **AND** never compute a NYC route or publish the destination target to home helpers

#### Scenario: Destination fallback and clock changes
- **WHEN** an empty or unavailable calendar requires fallback while away
- **THEN** use the configured fallback wall time in the destination, applying the existing window policy and elapsed leads across DST
- **AND** emit absolute instants and never retain a wake from another travel generation

#### Scenario: Destination changes during planning
- **WHEN** a second destination supersedes a calculation for the first
- **THEN** the first result cannot arm or rearm any wake
