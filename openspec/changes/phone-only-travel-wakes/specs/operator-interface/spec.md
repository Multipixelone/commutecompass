# Spec Delta

## MODIFIED Requirements

### Requirement: Travel mode controls
`travel set` SHALL accept `UTC` or an area-qualified IANA zone and keep NYC commute jobs and home wake publication paused until `travel clear`. `travel clear` SHALL retire overdue pings instead of replaying them and SHALL require a new wake publish before home wakes resume. A change of travel generation SHALL retire prior paired instructions on the next verified pull; neither command directly cancels alarms already copied to a device.

#### Scenario: Invalid zone
- **WHEN** `travel set PST` is run
- **THEN** it exits 64 and the current travel state is unchanged

#### Scenario: Scheduled job while away
- **WHEN** a timer runs `morning` or `poll` during travel
- **THEN** the job does no work, prints no travel message and exits 0

#### Scenario: Manual command while away
- **WHEN** an operator runs `refresh` or `alarm wake`, or a skill script sets `COMMUTECOMPASS_INTERACTIVE=1`
- **THEN** the command explains the pause and exits 0 without running

#### Scenario: Damaged travel state
- **WHEN** the travel state file is invalid
- **THEN** travel commands and `poll` exit 75 and the file is not repaired or treated as home

#### Scenario: Automatic publication away
- **WHEN** `tomorrow` or `alarm publish` runs during confirmed travel
- **THEN** it SHALL refresh only destination phone planning without sending NYC commute notices or enabling the master
- **AND** success SHALL NOT be presented as evidence of phone registration or playback
