# Tasks

## 1. Destination planning

- [ ] 1.1 Extend travel and alarm tests for destination calendars, fallback, 04:00 boundaries, DST, changed generations, master-off and no home publication. Establish failures before changing implementation.
- [ ] 1.2 Add generation-bound destination planning and private persistence. Wire travel transitions and scheduled publication without unpausing NYC jobs or modifying home history.

## 2. Silent delivery

- [ ] 2.1 Test and implement silent pending and active sessions, registration, protected final, snooze, confirmed dismissal and crash recovery in the daemon and paired ledger. Assert no home audio, wake acknowledgement or lighting inputs.
- [ ] 2.2 Verify explicit disable, skip, travel uncertainty, stale commands, destination changes and return with failed then successful home rearm. Preserve independent naps and normal home playback.
- [ ] 2.3 Update travel, HA and operator documentation. Run affected pytest targets, lint, type checks, strict change validation and synthetic gateway integration on Linux.

## 3. Link rollout and evidence

- [ ] 3.1 Verify the reviewed revision is available, update the infra pin and validate restricted gateway wiring and HA travel suppression. Preserve existing work and keep installation grants outside source.
- [ ] 3.2 With the master off and Clock backup retained, verify grants and deploy to Link. Check the running revision, private routing and wake capability without exposing credentials.
- [ ] 3.3 In a separately coordinated audible trial, verify phone-only travel playback, snooze and final, master-off withdrawal on a verified pull, and paired home delivery after rearm. Record device evidence separately from build results.
