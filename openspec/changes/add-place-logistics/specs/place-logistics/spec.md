## Purpose

Reaching a building and being ready inside can be minutes apart. The matched place note can supply this difference without changing how destinations resolve.

## ADDED Requirements

### Requirement: Effective timing
A winning physical place note SHALL move the requested arrival earlier by entry_minutes plus arrival_buffer_minutes and replace global physical prep with prep_minutes when specified. Preserve event bounds, existing buffers and one application of verified manual adjustments.

#### Scenario: Ready inside
- **WHEN** a 10:00 event needs 5 minutes entry, 10 early, 30 prep and 5 safety with a 09:10 route departure
- **THEN** target 09:45, leave 09:05 and prepare 08:35; a ten-minute earlier manual shift stays 08:25 after refresh

#### Scenario: Early start
- **WHEN** adjusted prep crosses 04:00
- **THEN** use the same elapsed timing for lookahead, reminders, Today and wake selection

### Requirement: Optional fields fail independently
Each minute value SHALL be an integer from 0 through 240 excluding booleans. Invalid optional fields MUST be ignored independently. Entrance, indoor waiting and packing guidance MUST remain advisory in Commonplace only.

#### Scenario: Bad optional prep
- **WHEN** a valid destination has boolean prep and zero arrival buffer
- **THEN** retain destination, honor zero and use global prep without exposing prose in logs, providers or reminders

### Requirement: Endpoint accounting
Entry time SHALL account only for access not already included in the route. The planner MUST NOT count the same walk twice.

#### Scenario: Station endpoint
- **WHEN** the route ends at a station and entry includes the remaining walk
- **THEN** reserve that walk once before the early-arrival allowance
