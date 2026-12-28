# Spec Delta

## MODIFIED Requirements

### Requirement: Travel-aware ringing
The daemon SHALL play local wake audio only when travel state is confirmed as home and not awaiting rearm. Naps SHALL remain available during travel without the home wake's nap cap. Unreadable state SHALL silence a wake without treating it as dismissed.

#### Scenario: Confirmed travel starts
- **WHEN** a wake is active and travel mode becomes active
- **THEN** its audio stops and it is not restored after return

#### Scenario: Travel state is temporarily unreadable
- **WHEN** a home wake is silenced by a read failure and the same home generation is later confirmed
- **THEN** its session and final can resume within normal recovery limits
- **THEN** controls used on an intervening nap are not replayed against it

#### Scenario: Away with master on
- **WHEN** a confirmed destination wake becomes due with the global master enabled
- **THEN** the daemon SHALL advance the paired wake from pending to active without Link audio, desktop dismissal, home lighting, home wake acknowledgement or critical home fallback for that wake
- **AND** an authorized phone can register, snooze eligible rings once per identity and confirm completion of the matching final only

#### Scenario: Disabled while away
- **WHEN** the master is turned off during a pending or active destination wake
- **THEN** withdraw it through the paired feed, reject late commands and issue no new wake until explicitly enabled
- **AND** do not claim an offline phone received the withdrawal

#### Scenario: Return home
- **WHEN** travel clears or changes destination
- **THEN** retire previous-generation sessions and reject their delayed actions, including after restart
- **AND** resume home delivery on both eligible devices only after fresh verified home rearm
