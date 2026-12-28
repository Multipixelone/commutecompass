## Purpose

A planned departure is not evidence of boarding. Commonplace needs to distinguish scheduled activities from observed progress before tailoring suggestions.

## ADDED Requirements

### Requirement: Separate schedule from observation
An opt-in private projection SHALL distinguish verified scheduled prep or a complete between-commitments gap from observed home or proximity to one physical commitment. It MUST NOT infer attendance, readiness, departure or return from time, reminders or ETA.

#### Scenario: Home during prep
- **WHEN** a reliable home observation coincides with verified prep
- **THEN** both facts coexist; passing leave time alone never establishes transit

#### Scenario: Unsupported states
- **WHEN** no reliable passive evidence supports readiness or outbound or return progress
- **THEN** ready, in transit and returning remain unknown even after event end

#### Scenario: Ambiguous evidence
- **WHEN** two destinations match or the timeline is partial
- **THEN** omit ambiguous presence or unsupported between status respectively

### Requirement: Ephemeral attribution
Evidence SHALL expire at the earliest input expiry, phase boundary or Today expiry and match the active revision, applicable occurrence bounds and journey. The producer MUST NOT retain traces, export fixes or alter scheduling state.

#### Scenario: Retiming
- **WHEN** the same opaque ID survives a changed start or travel generation
- **THEN** discard prior attribution even if IDs match

#### Scenario: Unauthorized or unreliable
- **WHEN** access is disabled, travel isolation applies or a fix is stale, future or inaccurate
- **THEN** omit observed context without changing plan bytes, pings or core Today

### Requirement: Passive departure detection
The producer SHALL derive coarse proximity and departure automatically from authorized Home Assistant observations without manual check-ins. A departure MUST require a reliable recent zone transition. It MUST NOT imply boarding or a specific journey without corroboration.

#### Scenario: Leaving home
- **WHEN** fresh accurate observations move unambiguously from inside to outside the home zone
- **THEN** report departure to the authorized reader without a tap, raw coordinates or an inferred train

#### Scenario: Uncertain exit
- **WHEN** the only evidence is an away fix or accuracy overlaps the zone boundary
- **THEN** do not claim departure or require manual confirmation
