## MODIFIED Requirements

### Requirement: Live route selection
Live routing SHALL request alternatives arriving by the effective arrival target (event start minus matched entry and early-arrival minutes, both default zero) and select the usable alternative with the lowest score of walking seconds plus 180 seconds per transfer plus 0.1 times total duration in seconds. Malformed alternatives and alternatives known to miss a place-adjusted target SHALL be skipped.

#### Scenario: Equal duration alternatives
- **WHEN** one extra transfer saves 179 seconds of walking at equal total duration
- **THEN** the direct trip wins; if the saving is 181 seconds the transfer wins

#### Scenario: One alternative is malformed
- **WHEN** a nested boarding step cannot be parsed in one alternative but another is usable
- **THEN** the broken trip is rejected rather than scored as walking only, and the usable trip retains its original provider index

#### Scenario: Walk between two trains
- **WHEN** a walking step separates two transit steps
- **THEN** the change counts as one transfer

#### Scenario: Live routing yields nothing
- **WHEN** the API key is missing, the request fails, the status is not `OK`, or no alternative is usable
- **THEN** live routing returns no route and the planner uses its fallbacks

#### Scenario: Entry allowance
- **WHEN** a train arrives at 09:50 for a 10:00 event with 15 minutes of place allowances
- **THEN** exclude it from the 09:45 search

### Requirement: Leave and preparation times
The planner SHALL set leave time to the route departure minus the safety, weather and real-time buffers, and preparation time to leave time minus matched place prep or, if absent, `prep.prep_minutes`, before manual adjustments. The plan SHALL keep the unbuffered departure and the total buffer. Subtraction SHALL use elapsed time across daylight-saving changes.

#### Scenario: Scheduled train arrives early
- **WHEN** a live route has a valid departure and arrives well before the event starts
- **THEN** leave time is based on the route departure, not on event start minus duration

#### Scenario: No current departure time
- **WHEN** the route is approximate or has no valid overall departure
- **THEN** departure is the effective arrival target minus route duration

#### Scenario: Buffer crosses the repeated autumn hour
- **WHEN** a 30-minute buffer spans a daylight-saving change
- **THEN** leave time is exactly 30 elapsed minutes before departure

#### Scenario: Duration fallback
- **WHEN** a 30-minute estimate serves a 09:45 adjusted arrival
- **THEN** use 09:15 before safety, weather and real-time buffers
