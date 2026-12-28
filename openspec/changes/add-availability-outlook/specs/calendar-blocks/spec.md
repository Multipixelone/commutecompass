## MODIFIED Requirements

### Requirement: Blocks never affect the schedule
In Today a block SHALL only add an entry to `timeline.flexible_blocks`. A separate availability forecast MAY exclude block overlaps from its own search results. It SHALL NOT change commitments, usable or trailing intervals, sleep, alarms, journeys, expiries, the plan or its revision, and SHALL NOT be available through event details.

#### Scenario: Block overlaps protected time
- **WHEN** blocks overlap free time, preparation, a commitment or the sleep window
- **THEN** the rest of Today and the whole plan are the same as without blocks

#### Scenario: Block changes
- **WHEN** a block is added between refreshes and the schedule is unchanged
- **THEN** Today shows it and the plan's revision does not advance

#### Scenario: Traveling
- **WHEN** travel mode is active
- **THEN** blocks are still shown, for the travel waking day, under the same rules

#### Scenario: Independent search
- **WHEN** a block occupies an otherwise matching forecast gap
- **THEN** the forecast excludes that overlap without modifying Today usable intervals or the plan
