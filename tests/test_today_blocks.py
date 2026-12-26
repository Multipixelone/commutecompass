"""Flexible blocks in Today: read apart from the schedule and never planned around.

Synthetic upstream responses only. Creating blocks is in test_today_block_writer.py.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event as ThreadEvent
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from commutecompass.config import CalendarSpec, Config, load_config
from commutecompass.store import Store
from commutecompass.today import (
    AlarmEvidence,
    BlocksObservation,
    Commitment,
    FlexibleBlock,
    PlannedObservation,
    SnapshotStore,
    SourceObservation,
    WakingDay,
)
from commutecompass.today import service as today_service
from commutecompass.today.blocks import observe_blocks
from commutecompass.today.planning import observe_timing
from commutecompass.today.schema import document_validator
from commutecompass.travel import set_travel

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T16:42:00Z")
_DAY = WakingDay(_at("2026-12-21T09:00:00Z"), _at("2026-12-22T09:00:00Z"))
_WORK = CalendarSpec(id="work@example.test", name="Synthetic work")
_DISABLED = CalendarSpec(id="Disabled@example.test", name="Synthetic disabled", enabled=False)
_BLOCKS_ID = "blocks@example.test"
_BLOCKS = CalendarSpec(id=_BLOCKS_ID, name="Flexible blocks")
_EVENT_ID = "0123456789abcdef0123456789abcdef"
# Shared with Commonplace (ADR 0021): SHA-256 of the compact JSON pair of the two above.
_BLOCK_ID = "cb160a2b4c84f8a4962d5ce3c39d477ea2806a8dab55c83db77b0b76772f744e"


def _row(
    identity: str = _EVENT_ID, start: str = "2026-12-21T17:00:00Z",
    end: str = "2026-12-21T17:45:00Z", **extra: object,
) -> dict[str, Any]:
    return {
        "id": identity, "status": "confirmed", "summary": "SENTINEL album",
        "start": {"dateTime": start}, "end": {"dateTime": end}, **extra,
    }


def _observe(*pages: object) -> BlocksObservation | None:
    """Read ``pages`` in order; each token is the index of the next page."""
    def fetch(_start: datetime, _end: datetime, token: str | None) -> object:
        page = pages[int(token or 0)]
        if isinstance(page, Exception):
            raise page
        return page

    return observe_blocks(_BLOCKS, _DAY, fetch_page=fetch, clock=lambda: _NOW)


_SHIFT = Commitment(
    "fixture-shift", _at("2026-12-21T23:00:00Z"), _at("2026-12-22T04:00:00Z"),
    mode="in_person", prep_at=_at("2026-12-21T21:30:00Z"), leave_at=_at("2026-12-21T22:12:00Z"),
    journey_end_at=_at("2026-12-22T04:45:00Z"), return_confirmed=True,
)
_SOURCE = SourceObservation(
    _WORK.id, _NOW, _NOW + timedelta(minutes=3), covered_day=_DAY, commitments=(_SHIFT,),
)
_ALARM = AlarmEvidence(planned=PlannedObservation(
    _NOW, _NOW + timedelta(minutes=2), "scheduled", "wake", _at("2026-12-22T14:00:00Z"),
))


def _publish(
    blocks: BlocksObservation | None, sources: tuple[SourceObservation, ...] = (_SOURCE,),
) -> tuple[dict[str, Any], dict[str, Any]]:
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    today = json.loads(store.publish(today_service.ZONE, sources, alarm=_ALARM, blocks=blocks).body)
    plan = store.read_plan()
    assert plan is not None
    return today, json.loads(plan.body)


def _wire(blocks: BlocksObservation | None) -> Any:
    """``flexible_blocks``, or None if omitted."""
    return _publish(blocks)[0]["timeline"].get("flexible_blocks")


_ONE = BlocksObservation(_NOW, _NOW + timedelta(minutes=3), _DAY, (
    FlexibleBlock(_BLOCK_ID, _at("2026-12-21T17:00:00Z"), _at("2026-12-21T17:45:00Z")),
))


# Catches: a block subtracted from free time, delaying sleep, or changing the plan,
# its revision or any expiry. The blocks cover free time, preparation, the shift and
# the hours in which sleep would start.
def test_blocks_only_ever_add_their_own_field(fixtures_dir: Path) -> None:
    expected, expected_plan = _publish(None)
    # Controls: there is something for a block to disturb.
    assert expected["timeline"]["usable_intervals"] and "sleep_opportunity" in expected
    spans = [("17:00", "17:45"), ("21:00", "22:30"), ("23:30", "23:45")]
    blocks = tuple(
        FlexibleBlock(f"{n}" * 64, _at(f"2026-12-21T{start}:00Z"), _at(f"2026-12-21T{end}:00Z"))
        for n, (start, end) in enumerate(spans)
    ) + (FlexibleBlock("f" * 64, _at("2026-12-22T04:30:00Z"), _at("2026-12-22T08:30:00Z")),)
    today, plan = _publish(replace(_ONE, blocks=blocks))
    # The vendored schema predates blocks, so it stands in for an older reader.
    old = json.loads((fixtures_dir / "today" / "today.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(old).validate(today)
    assert len(today["timeline"].pop("flexible_blocks")) == 4
    assert today == expected
    assert plan == expected_plan


def test_a_changed_block_does_not_advance_the_schedule_revision() -> None:
    now = _NOW
    store = SnapshotStore(lambda: now, validate_document=document_validator())
    store.publish(today_service.ZONE, (_SOURCE,), blocks=replace(_ONE, blocks=()))
    before = store.read_plan()
    now += timedelta(seconds=10)
    today = store.publish(today_service.ZONE, (_SOURCE,), blocks=_ONE)
    assert _BLOCK_ID.encode() in today.body
    assert store.read_plan() == before


# Catches: blocks shown past the evidence for them, or shortening the timeline's life.
@pytest.mark.parametrize("blocks", [
    replace(_ONE, expires_at=_NOW + timedelta(seconds=179)),
    replace(_ONE, observed_at=_NOW - timedelta(seconds=1)),
    replace(_ONE, observed_at=_NOW + timedelta(seconds=1)),
    replace(_ONE, covered_day=WakingDay(_DAY.start - timedelta(days=1), _DAY.start)),
    replace(_ONE, blocks=_ONE.blocks * 2),
    replace(_ONE, blocks=(replace(_ONE.blocks[0], end_at=_ONE.blocks[0].start_at),)),
], ids=["expires-first", "observed-first", "future", "other-day", "duplicate", "empty-span"])
def test_unusable_blocks_evidence_is_omitted_alone(blocks: BlocksObservation) -> None:
    assert _publish(blocks) == _publish(None)


def test_no_blocks_differs_from_unknown_and_needs_a_timeline() -> None:
    empty = replace(_ONE, blocks=())
    assert _wire(empty) == []
    assert _wire(None) is None
    unavailable, _ = _publish(empty, (SourceObservation(_WORK.id, None, None),))
    assert unavailable["timeline"]["availability"] == "unavailable"
    assert "flexible_blocks" not in unavailable["timeline"]


# Catches: wrong overlap at either edge, clipped times, text order across offsets,
# or an all-day or cancelled event shown as a block.
def test_feed_keeps_ordered_timed_blocks_that_overlap_the_day() -> None:
    observed = _observe({"nextPageToken": "1", "items": [
        _row("late", "2026-12-22T08:59:59Z", "2026-12-22T10:00:00Z"),
        _row("ends-at-start", "2026-12-21T08:00:00Z", "2026-12-21T09:00:00Z"),
        _row("starts-at-end", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z"),
        {"id": "all-day", "start": {"date": "2026-12-21"}, "end": {"date": "2026-12-22"}},
        {"id": "gone", "status": "cancelled"},
    ]}, {"items": [
        _row("early", "2026-12-21T03:30:00-05:00", "2026-12-21T04:30:00-05:00", summary=" "),
        _row(), _row("tie"),
    ]})
    items = _wire(observed)
    assert all(set(item) == {"id", "label", "start_at", "end_at"} for item in items)
    assert [(item["start_at"], item["end_at"], item["label"]) for item in items] == [
        ("2026-12-21T08:30:00Z", "2026-12-21T09:30:00Z", None),
        ("2026-12-21T17:00:00Z", "2026-12-21T17:45:00Z", "SENTINEL album"),
        ("2026-12-21T17:00:00Z", "2026-12-21T17:45:00Z", "SENTINEL album"),
        ("2026-12-22T08:59:59Z", "2026-12-22T10:00:00Z", "SENTINEL album"),
    ]
    tied = [item["id"] for item in items[1:3]]
    assert tied == sorted(tied) and _BLOCK_ID in tied


def test_feed_keeps_the_first_32_blocks() -> None:
    rows = [
        _row(f"block{n}", f"2026-12-21T17:{n:02}:00Z", "2026-12-21T18:00:00Z") for n in range(33)
    ]
    assert [item["start_at"] for item in _wire(_observe({"items": rows[::-1]}))] == [
        f"2026-12-21T17:{n:02}:00Z" for n in range(32)
    ]


# Catches: showing some blocks as if they were all of them.
@pytest.mark.parametrize("second", [
    OSError("SENTINEL outage"), {"kind": "calendar#events"}, [], {"items": [{"id": "broken"}]},
    {"items": [_row()]}, {"items": [], "nextPageToken": "1"}, {"items": [], "nextPageToken": 7},
], ids=["outage", "no-items", "not-a-page", "bad-item", "repeated", "token-cycle", "bad-token"])
def test_an_incomplete_read_is_unknown(second: object) -> None:
    first = {"items": [_row()], "nextPageToken": "1"}
    assert _wire(_observe(first, {"items": []})) is not None  # Control.
    assert _observe(first, second) is None


@pytest.fixture
def config(tmp_path: Path) -> Config:
    (tmp_path / "venues.yaml").write_text("[]")
    (tmp_path / "oauth.json").write_text(json.dumps({
        "refresh_token": "SENTINEL-refresh", "client_id": "synthetic",
        "client_secret": "SENTINEL-secret",
        "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
    }))
    Store(tmp_path / "planner.db").init_schema()
    return Config.model_validate({
        "origin": {"address": "Synthetic origin", "lat": 0, "lon": 0},
        "calendars": [_WORK, _DISABLED], "prep": {}, "scheduling": {},
        "paths": {"db_path": str(tmp_path / "planner.db"),
                  "venues_file": str(tmp_path / "venues.yaml"),
                  "oauth_token_path": str(tmp_path / "oauth.json")},
        "opencode_go": {"endpoint": "http://example.invalid"},
        "mta": {"subway_alerts_url": "", "lirr_alerts_url": "", "bus_alerts_url": ""},
    })


def _upstream(
    monkeypatch: pytest.MonkeyPatch, blocks: Callable[[], httpx.Response],
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "SENTINEL-access"})
        assert request.method == "GET"
        if request.url.path == f"/calendar/v3/calendars/{_BLOCKS_ID}/events":
            return blocks()
        assert request.url.path == f"/calendar/v3/calendars/{_WORK.id}/events"
        return httpx.Response(200, json={"items": [_row(
            "work", "2026-12-21T19:00:00Z", "2026-12-21T20:00:00Z", summary="Synthetic call",
            hangoutLink="https://example.invalid/call",
        )]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    return requests


def _collect(config: Config, blocks_calendar_id: str | None) -> today_service.Collection:
    result = today_service.collect(
        config, {_WORK.id: timedelta(hours=1)}, today_service.travel_context(config),
        blocks_calendar_id=blocks_calendar_id,
    )
    return today_service._read_worker_result(io.BytesIO(today_service._worker_payload(result)))


# Catches: blocks reaching the planner, event details or a log; lost in the worker
# handoff; dropped while traveling; or a failed read costing the schedule. The saved
# token is read-only, so showing blocks must not need the new permission.
@pytest.mark.parametrize("traveling", [False, True], ids=["home", "traveling"])
@pytest.mark.parametrize("read", ["ok", "http-error", "not-json"])
def test_collection_differs_only_in_blocks(
    config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    traveling: bool, read: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    if traveling:
        set_travel(config, "America/Chicago")
    replies: Mapping[str, httpx.Response] = {
        "ok": httpx.Response(200, json={"items": [_row(location="SENTINEL Street")]}),
        "http-error": httpx.Response(500, text="SENTINEL"),
        "not-json": httpx.Response(200, text="SENTINEL"),
    }
    requests = _upstream(monkeypatch, lambda: replies[read])
    planned: list[str] = []

    def timing(event: Any, *args: Any, **kwargs: Any) -> Any:
        planned.append(event.calendar_id)
        return observe_timing(event, *args, **kwargs)

    monkeypatch.setattr(today_service, "observe_timing", timing)
    without = _collect(config, None)
    assert without.blocks is None
    assert not any(_BLOCKS_ID in request.url.path for request in requests)
    caplog.clear()  # Ordinary calendar requests are out of scope here.

    result = _collect(config, _BLOCKS_ID)
    assert replace(result, blocks=None) == without
    assert set(planned) == (set() if traveling else {_WORK.id})
    if read == "ok":
        assert result.blocks is not None
        (block,) = result.blocks.blocks
        assert (block.occurrence_id, block.label) == (_BLOCK_ID, "SENTINEL album")
    else:
        assert result.blocks is None
    tokens = [request for request in requests if request.method == "POST"]
    assert tokens and all(b"scope" not in request.content for request in tokens)
    assert "SENTINEL" not in caplog.text and _BLOCKS_ID not in caplog.text


# Catches: a stalled blocks calendar using up the collector's time, which would lose
# the whole schedule.
def test_a_stalled_blocks_read_is_abandoned(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = ThreadEvent()

    def stall() -> httpx.Response:
        release.wait(10)
        return httpx.Response(200, json={"items": []})

    _upstream(monkeypatch, stall)
    monkeypatch.setattr(today_service, "BLOCKS_TIMEOUT", 0.01)
    try:
        result = _collect(config, _BLOCKS_ID)
        assert not release.is_set()
        assert result.blocks is None
        assert result.sources[0].commitments
    finally:
        release.set()


def test_blocks_are_skipped_when_the_schedule_used_the_time(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter([0.0])
    requests = _upstream(monkeypatch, lambda: httpx.Response(200, json={"items": []}))
    monkeypatch.setattr(
        today_service, "monotonic", lambda: next(ticks, today_service.COLLECT_TIMEOUT - 1),
    )
    result = _collect(config, _BLOCKS_ID)
    assert result.blocks is None and result.sources[0].commitments
    assert not any(_BLOCKS_ID in request.url.path for request in requests)


# Catches: the ID joining the settings that the planner, poll, morning, tomorrow,
# alarms and clarification share, all of which take their calendars from Config.
def test_blocks_calendar_is_not_in_the_shared_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_config(tmp_path, monkeypatch, f'blocks_calendar_id = "{_BLOCKS_ID}"')
    loaded = load_config(path)
    assert [calendar.id for calendar in loaded.calendars] == [_WORK.id, _DISABLED.id]
    assert _BLOCKS_ID not in loaded.model_dump_json()
    assert today_service._read_blocks_calendar_id(path) == _BLOCKS_ID


def _write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, today: str) -> Path:
    for name in ("GOOGLE_MAPS_API_KEY", "OPENCODE_GO_TOKEN"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "{}")
    path = tmp_path / "config.toml"
    path.write_text(f"""
[origin]
address = "Synthetic origin"
lat = 0.0
lon = 0.0
[prep]
[scheduling]
[paths]
venues_file = "{tmp_path}/venues.yaml"
db_path = "{tmp_path}/state.db"
oauth_token_path = "{tmp_path}/oauth.json"
[opencode_go]
endpoint = "https://example.invalid"
[mta]
subway_alerts_url = ""
lirr_alerts_url = ""
bus_alerts_url = ""
[notify]
mode = "stdout"
[[calendars]]
id = "{_WORK.id}"
name = "Synthetic work"
[[calendars]]
id = "{_DISABLED.id}"
name = "Synthetic disabled"
enabled = false
[today]
{today}
""", encoding="utf-8")
    return path


# Catches: planning around the blocks calendar because it is also an ordinary one, or
# starting with an ID that can only fail later.
@pytest.mark.parametrize(("value", "starts"), [
    (f'"{_BLOCKS_ID}"', True), ('""', False), ('" \\t"', False), (f'" {_BLOCKS_ID}"', False),
    (f'"{_BLOCKS_ID}\\n"', False), ("7", False), (f'"{_WORK.id}"', False),
    (f'"{_DISABLED.id}"', False),
])
@pytest.mark.parametrize("worker", [False, True], ids=["service", "worker"])
def test_unusable_blocks_calendar_stops_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    value: str, starts: bool, worker: bool,
) -> None:
    path = _write_config(tmp_path, monkeypatch, f"blocks_calendar_id = {value}")
    received: list[object] = []

    def record(*_args: object, blocks_calendar_id: str | None, **_kwargs: object) -> object:
        received.append(blocks_calendar_id)
        return today_service.Collection((), AlarmEvidence())

    monkeypatch.setattr(today_service, "collect", record)
    monkeypatch.setattr(today_service, "_run", record)
    monkeypatch.setattr("sys.argv", [
        "commutecompass-today", "--config", str(path), *(["--worker"] if worker else []),
    ])
    # The worker writes its result to the binary stream, which capfd still catches.
    assert today_service.main() == (0 if starts else 1)
    assert received == ([_BLOCKS_ID] if starts else [])
    assert "example.test" not in capfd.readouterr().err
