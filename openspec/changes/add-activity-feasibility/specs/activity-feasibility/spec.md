## Purpose

An empty calendar gap doesn't say whether a workout, shower and two trips fit before work.

## ADDED Requirements

### Requirement: Assess one itinerary
The assessment SHALL charge each required leg, transition, activity, preparation and buffer once, respecting all protected intervals and the requested start no earlier than now.

#### Scenario: Return first
- **WHEN** a workout fits but travel back and shower exceed verified adjusted prep
- **THEN** the round trip does not fit

#### Scenario: Direct onward
- **WHEN** the activity ends near work
- **THEN** use the onward route and remaining required work prep instead of charging the original commute too

### Requirement: Grade without a second clock
The private response SHALL give grade, bounded reasons, cost components, evidence identity and expiry, never residual slack. It MUST NOT change a schedule, block or notification.

#### Scenario: Thresholds
- **WHEN** verified elapsed margin is negative, zero to under five minutes, five to under fifteen, or at least fifteen
- **THEN** return does_not_fit, tight, fits or comfortable respectively for this itinerary only

#### Scenario: Insufficient evidence
- **WHEN** a leg is approximate, costs unspecified, coverage partial, travel unsupported or the revision expired or replaced
- **THEN** return unknown, even if an offline plan survives

### Requirement: Conservative activity costs
Each explicit activity or transition duration SHALL be fixed or an ordered nonnegative range. The assessment SHALL use each upper bound once and report the duration assumed, not spare time. Missing or invalid required durations MUST NOT produce a positive grade. Tight SHALL be a warning, not a recommendation.

#### Scenario: Variable duration
- **WHEN** a 15–45 minute activity has 35 usable minutes after other costs
- **THEN** assess 45 minutes and return does_not_fit rather than using the midpoint

#### Scenario: Mixed costs
- **WHEN** a 3-minute task precedes a 15–45 minute task
- **THEN** charge 48 minutes before other costs, without a generic multiplier

#### Scenario: Invalid input
- **WHEN** a required range is reversed, negative or incomplete
- **THEN** reject invalid input or return unknown for missing evidence; never substitute a preset
