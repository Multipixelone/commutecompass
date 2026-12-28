## MODIFIED Requirements

### Requirement: Place notes are read-only and isolated

When a place-note folder is configured, the system SHALL read its top-level Markdown notes without changing them. Only the winning note SHALL carry its validated logistics, never an address match after resolution. For each note it SHALL use the first usable value from `station`, `address` and `coordinates`. An unusable note SHALL NOT stop other notes from loading, and warnings SHALL NOT include note names or contents.

#### Scenario: Station and address are both present

- **WHEN** a note has a usable station, address and coordinates
- **THEN** the station is the destination and keeps the coordinates

#### Scenario: Unsafe or malformed note

- **WHEN** a note is malformed, oversized, not UTF-8, a symlink or not a regular file
- **THEN** it is skipped and the other notes remain available

#### Scenario: Folder is unavailable

- **WHEN** the configured folder cannot be read
- **THEN** planning continues with configured venues and logs a warning

#### Scenario: Same building
- **WHEN** a zone wins or contested notes share a destination
- **THEN** no note logistics are inherited
