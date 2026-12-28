## Purpose

A waking-day snapshot cannot answer which evenings next week have room for a two-hour activity. Commonplace needs windows that account for getting there and back.

## ADDED Requirements

### Requirement: Contiguous availability
The private outlook SHALL cover the current New York waking day and thirteen more at local 04:00 boundaries, clip to now and return ordered maximal gaps meeting a positive duration in elapsed minutes.

#### Scenario: Clock changes
- **WHEN** a gap spans a DST change
- **THEN** an exact elapsed fit qualifies but a second short or two disconnected gaps do not

#### Scenario: Protected time
- **WHEN** nested events, verified adjusted preparation extending from day fifteen, required onward or return travel, protected sleep and flexible blocks overlap
- **THEN** exclude their union including any block beyond Today's display limit

### Requirement: Independent evidence
The forecast SHALL publish its own identity, timezone, observation, expiry and per-day coverage. Reads MUST NOT trigger provider work, reveal event details or mutate Today, plans or alarms.

#### Scenario: Missing coverage
- **WHEN** calendar pagination, required travel, sleep policy or enabled block coverage is incomplete
- **THEN** withhold matches across the affected range, retain independent days and distinguish unknown from verified empty

#### Scenario: Invalidation
- **WHEN** travel context changes, a waking day rolls over or evidence expires during failed refresh
- **THEN** do not serve prior matches or renew evidence; calendar-only travel mode cannot certify travel-aware windows

### Requirement: Sleep and return protection
The outlook SHALL protect midnight through 09:00 New York local time unless a closing shift or required wake supersedes that policy. It SHALL exclude flexible blocks by default and require verified return travel before offering post-trip time at home. Return details MUST stay private.

#### Scenario: Ordinary night
- **WHEN** a sleep interval spans a waking-day boundary
- **THEN** exclude both portions up to 09:00 local, without changing wake settings

#### Scenario: Exceptional night
- **WHEN** a close or required wake applies
- **THEN** use verified replacement protection or mark the affected period unknown

#### Scenario: Return home
- **WHEN** a commitment ends at 18:00 and verified travel home takes 40 minutes
- **THEN** offer no home window before 18:40 and omit the journey details; without verified travel withhold the affected gap
