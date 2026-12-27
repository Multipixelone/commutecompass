"""A failed Today worker is not evidence that the waking-day plan changed."""

import json
from argparse import Namespace
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

from test_alarm import _config
from test_today_plan import _DAY, _NOW, _SOURCE, _Clock

from commutecompass.today import AlarmEvidence, SnapshotStore, service
from commutecompass.today.snapshot import SnapshotContext


def test_failed_collection_preserves_plan_without_renewing_live_evidence(tmp_path: Path) -> None:
    config = _config(tmp_path)
    context = service.travel_context(config)
    clock = _Clock(_NOW)
    source = replace(_SOURCE, source_id=config.calendars[0].id)
    healthy = service.Collection((source,), AlarmEvidence(), context)
    initial_plan: bytes | None = None

    def advance(
        store: SnapshotStore, current: SnapshotContext | None, stopping: Event,
        _block_created: Event, _started: float,
    ) -> None:
        nonlocal initial_plan
        assert current == context
        plan = store.read_plan()
        assert plan is not None
        if initial_plan is None:
            document = json.loads(plan.body)
            assert document["coverage"] == "complete" and document["journeys"]
            initial_plan = plan.body
            clock.set(_NOW + timedelta(seconds=30))
            return

        stopping.set()
        assert plan.body == initial_plan  # Includes revision, observation and expiry.
        # A disconnected plan can describe the trip, but not current availability.
        clock.set(_NOW + timedelta(minutes=3))
        live = store.read()
        assert live is None or json.loads(live.body)["timeline"]["availability"] == "unavailable"
        assert store.read_plan() == plan
        clock.set(_DAY.end)
        assert store.read_plan() is None

    args = Namespace(socket_path=tmp_path / "today.sock", reader_group=None)
    with (
        patch.object(service, "TodayServer"),
        patch("signal.signal"),
        patch.object(service, "_clock", clock),
        patch.object(service, "_refresh", side_effect=[healthy, None]) as refresh,
        patch.object(service, "_wait_for_refresh", advance),
    ):
        service._run(args, config, sleep_goal_minutes=480)
    assert refresh.call_count == 2
