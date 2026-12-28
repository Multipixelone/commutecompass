## 1. Contract and implementation

- [x] 1.1 Document the private outlook schema and add fixtures distinguishing unknown, empty and partial days; verify no provider IDs or private details.
- [x] 1.2 Build the isolated horizon collector; test pagination failure, day-15 prep, adjusted timing, missing returns and worker budget exhaustion.
- [x] 1.3 Implement merged protections and duration search with tests for DST, exact fits, sleep, nested events and a 33rd block.
- [x] 1.4 Wire bounded companion reads and document expiry; test stale refresh, travel isolation and zero provider calls on GET.
- [x] 1.5 Test sleep across 04:00 and DST, closing-shift and required-wake exceptions, hidden return timing, missing routes and default block exclusion.

## 2. Verification and rollout

- [x] 2.1 Run outlook and Today block, sleep and travel suites together; verify forecast failure leaves live schedule bytes unchanged.
