# Today v1 Python API (synthetic slice)

This package does not start a service on import or integrate with the planner,
Home Assistant or alarm delivery. The wire contract is Commonplace
`6594aba615f0a2ec491e3647568fdf10e9ac4016`, `contracts/commutecompass/v1`.
The publisher accepts a trusted schema validator so the same pinned, read-only
schema can be used in both repositories without copying it into this package.

```python
import json
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator

from commutecompass.today import Commitment, SnapshotStore, SourceObservation, TodayServer, waking_day

# Pass the pinned Commonplace today.schema.json as argv[1].
schema_path = Path(sys.argv[1])
schema = json.loads(schema_path.read_text(encoding="utf-8"))
validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


class Clock:
    now = at("2026-12-21T16:42:00Z")

    def __call__(self) -> datetime:
        return self.now


clock = Clock()  # In a test, assign a different UTC instant to clock.now to advance.
zone = "America/New_York"
shift = Commitment(
    "synthetic-shift", at("2026-12-21T23:00:00Z"), at("2026-12-22T04:00:00Z"),
    label="Sample shift", mode="in_person", prep_at=at("2026-12-21T21:30:00Z"),
    leave_at=at("2026-12-21T22:12:00Z"),
)
source = SourceObservation(
    "synthetic-calendar", clock.now, at("2026-12-21T16:45:00Z"),
    commitments=(shift,), covered_day=waking_day(clock.now, zone),
)
store = SnapshotStore(clock, validate_document=validator.validate)
with TemporaryDirectory() as run_dir:
    socket_path = Path(run_dir) / "today.sock"
    with TodayServer(socket_path, store):
        # GET initially returns 503 without attempting a fetch.
        published = store.publish(zone, (source,))
        # Query GET /v1/today on socket_path with curl or a Unix-socket HTTP client.
        # published.body is immutable JSON bytes; published.expires_at is UTC.
    # The server stopped and removed its own socket, leaving run_dir intact.
```

- `waking_day(now, zone)` returns UTC bounds for the half-open local 04:00
  interval; `project_today(now, zone, sources)` returns a fresh document without
  reading a clock or a source. Every injected date-time must be aware. Input
  occurrence IDs must already be opaque and stable, and optional labels must
  be safe for display (never raw provider IDs, addresses or descriptions).
- Supply one `SourceObservation` per configured source, including an explicit
  `(source_id, None, None)` record for a missing or failed source. A fresh record
  with `covered_day=None` is explicitly incomplete. Only set `covered_day` if
  the evidence covers all event and preparation overlaps for those bounds,
  including preparation for events later than the day. The observation expiry
  must account for the earliest expiry of evidence it relies on. A complete,
  fresh observation of an empty source can yield an available empty timeline;
  no inputs or all failed/expired inputs yield an unavailable timeline.
- `SnapshotStore.publish` reads the supplied UTC clock and atomically installs
  bytes plus metadata only after validating. A failure raises and leaves the
  previous publication untouched. The clock should be fast and thread-safe.
  `read()` applies the root half-open freshness range; branch expiry remains
  in the bytes for the reader to apply independently. All alarm branches are
  explicitly unknown in this slice.
- Linux only for the socket server (requires `/proc/self/fd`). The parent must
  already exist, be owned by the serving user and be mode 0700. No startup
  unlink, TCP or socket group access. The HTTP server closes after one request;
  saturated connections and connections that run past the absolute deadline
  are closed without waiting. `start()`/`close()` are available instead of the
  context manager. Use a new instance to simulate a restart.
