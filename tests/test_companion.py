"""Private companion listener and publication lifetimes, not provider algorithms."""

import json
import socket
import stat
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from http.client import HTTPResponse
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any
from unittest.mock import Mock

import pytest
from test_alarm import _config
from test_today_plan import (
    _NOW,
    _SHIFT,
    _SOURCE,
    _ZONE,
    _Clock,
    _request,
    socket_path,  # noqa: F401
)

from commutecompass.config import Config
from commutecompass.today import Commitment, SnapshotStore, activity_worker, companion
from commutecompass.today.assessment import assess, prepare_assessment
from commutecompass.today.companion import Companion
from commutecompass.today.companion_evidence import CompanionEvidence, TravelPolicy
from commutecompass.today.companion_server import MAX_REQUEST_BYTES, CompanionServer, _serve
from commutecompass.today.http import REQUEST_TIMEOUT_SECONDS
from commutecompass.today.journey import JourneyContext
from commutecompass.today.outlook import Outlook
from commutecompass.today.schema import document_validator
from commutecompass.today.service import CompanionPolicy
from commutecompass.today.snapshot import SnapshotContext

_HOME = SnapshotContext(_ZONE, "home-a", traveling=False, rearm_pending=False)
_MINUTE = timedelta(minutes=1)
_SOURCES = (replace(_SOURCE, expires_at=_NOW + _MINUTE),)
_FORECAST = Outlook("forecast-a", _NOW, _NOW + 2 * _MINUTE, _HOME, _SOURCE.commitments, ())


def _binding(item: Commitment, source: str, version: str) -> dict[str, Any]:
    return {"source": source, "version": version, "occurrence_id": item.occurrence_id,
            "start_at": item.start_at.isoformat(), "end_at": item.end_at.isoformat()}


def _schedule(store: SnapshotStore) -> tuple[bytes, bytes]:
    today, plan = store.read(), store.read_plan()
    assert today is not None and plan is not None
    return today.body, plan.body


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def context() -> Mock:
    return Mock(return_value=_HOME)


@pytest.fixture
def reader(clock: _Clock, context: Mock, monkeypatch: pytest.MonkeyPatch) -> Iterator[Companion]:
    store = SnapshotStore(clock, validate_document=document_validator(), read_context=context)
    today = store.publish(_ZONE, _SOURCES, context=_HOME)
    instance = Companion(store, clock, journey_context=True)
    instance.publish_today(today, _SOURCES)
    # Check attempted writes even if exceptions get swallowed by the dispatcher.
    forbidden = Mock(side_effect=AssertionError("unexpected side effect"))
    for target in (
        "commutecompass.today.block_writer.BlockWriter.__call__",
        "commutecompass.store.Store.upsert_plan", "commutecompass.store.Store.schedule_ping",
        "commutecompass.store.Store.save_alarm_manual", "commutecompass.store.Store.cancel_pings",
        "commutecompass.ha_client.push_tomorrow_alarm",
        "commutecompass.notify.HomeAssistantAlarmNotifier.send",
        "commutecompass.notify.TelegramNotifier.send", "commutecompass.notify.StdoutNotifier.send",
        "socket.create_connection", "socket.getaddrinfo",
    ):
        monkeypatch.setattr(target, forbidden)
    try:
        yield instance
    finally:
        instance.close()
        forbidden.assert_not_called()


def test_private_listener(socket_path: Path, reader: Companion) -> None:  # noqa: F811
    reader.publish_outlook(_FORECAST)
    with CompanionServer(socket_path, reader):
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        code, _, body = _request(socket_path, b"GET /v1/outlook HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert code == 200 and json.loads(body)["forecast_id"] == _FORECAST.version
    assert not socket_path.exists()


def _http(reader: Companion, route: str, data: dict[str, Any] | None = None,
          *, status: int = 200) -> dict[str, Any]:
    # Exercise the real dispatcher without requiring Linux's procfs-pinned listener.
    method = "GET" if data is None else "POST"
    request = f"{method} /v1/{route} HTTP/1.1\r\nHost: localhost\r\n".encode()
    body = b""
    if data is not None:
        body = json.dumps(data).encode()
        request += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n".encode()
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(REQUEST_TIMEOUT_SECONDS)
        client.sendall(request + b"\r\n" + body)
        _serve(server, monotonic() + REQUEST_TIMEOUT_SECONDS, reader)
        server.shutdown(socket.SHUT_WR)
        with HTTPResponse(client) as response:
            response.begin()
            assert response.status == status
            assert response.getheader("Cache-Control") == "no-store"
            assert response.headers.get_content_type() == "application/json"
            result = response.read(65_537)
            assert int(response.headers["Content-Length"]) == len(result) <= 65_536
            document: object = json.loads(result)
            assert isinstance(document, dict)
            return document


def test_private_reads_never_collect_or_dispatch_blocks(
    reader: Companion, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _schedule(reader.store)
    reader.publish_outlook(_FORECAST)
    provider = Mock(side_effect=AssertionError("read contacted provider"))
    monkeypatch.setattr(companion, "collect_outlook", provider)
    monkeypatch.setattr(activity_worker, "prepare", provider)
    monkeypatch.setattr(JourneyContext, "refresh", provider)
    for _ in range(2):
        outlook = _http(reader, "outlook")
        assert outlook["forecast_id"] == _FORECAST.version
        assert outlook["days"][0]["windows"]
        wire = json.dumps(outlook, ensure_ascii=False)
        assert _SOURCE.source_id not in wire and _SHIFT.occurrence_id not in wire
        assert _SHIFT.label and _SHIFT.label not in wire
        assert not _http(reader, "availability/1441")["days"][0]["windows"]
        journey = _http(reader, "journey-context")
        assert journey["revision"] == json.loads(before[1])["revision"]
        assert datetime.fromisoformat(journey["expires_at"]) == _NOW + _MINUTE
    _http(reader, "blocks", {}, status=404)
    _http(reader, "assessment", {"place_id": "a" * MAX_REQUEST_BYTES}, status=400)
    provider.assert_not_called()
    assert _schedule(reader.store) == before


def test_recurring_evening_lookup_needs_live_forecast(
    reader: Companion, clock: _Clock,
) -> None:
    before = _schedule(reader.store)
    occurrences = tuple(Commitment(
        f"class-{day}", datetime.fromisoformat(f"2026-12-{day}T15:00:00Z"),
        datetime.fromisoformat(f"2026-12-{day}T16:00:00Z"), mode="remote",
        prep_at=datetime.fromisoformat(f"2026-12-{day}T14:45:00Z"), label="Same class",
    ) for day in (22, 23))
    forecast = replace(_FORECAST, commitments=occurrences)
    requests = [{**_binding(item, "outlook", forecast.version), "kind": "evening_before"}
                for item in occurrences]
    assert _http(reader, "anchor", requests[0])["status"] == "unknown"
    reader.publish_outlook(forecast)
    windows = _http(reader, "availability/60")
    for request, expected in zip(requests, ("2026-12-22T01:00:00Z", "2026-12-23T01:00:00Z"),
                                 strict=True):
        result = _http(reader, "anchor", request)
        assert result["anchor_at"] == expected  # 20:00 EST on the preceding civil date
        assert result["occurrence_id"] == request["occurrence_id"]
        assert not {"items", "completion", "completed"}.intersection(result)
    assert _http(reader, "availability/60") == windows
    clock.set(forecast.expires_at)
    assert _http(reader, "anchor", requests[1])["status"] == "unknown"
    _http(reader, "outlook", status=503)
    assert _schedule(reader.store) == before


def _activity(source: str, version: str) -> dict[str, Any]:
    return {**_binding(_SHIFT, source, version), "mode": "round_trip", "origin_id": "origin",
            "place_id": "studio", "earliest_start": "2026-12-21T17:00:00Z",
            "activity_seconds": [1800], "transition_seconds": [300], "prep_seconds": 300}


def _prepare(config: Config, request: dict[str, object], evidence: CompanionEvidence,
             now: datetime) -> CompanionEvidence:
    policy = TravelPolicy("origin", _SHIFT.occurrence_id, 0)
    return prepare_assessment(request, replace(evidence, policy=policy), now,
                              lambda a, b, ready: ready + 10 * _MINUTE)


@pytest.mark.parametrize(("away", "grade"), [(False, "comfortable"), (True, "unknown")])
def test_today_assessment_cannot_assume_instant_return_to_origin(
    clock: _Clock, away: bool, grade: str,
) -> None:
    # The activity departs from home exactly when the earlier appointment ends.
    # Its two verified legs say nothing about getting home from that appointment.
    prior = Commitment(
        "prior", _NOW - 12 * _MINUTE, _NOW + 18 * _MINUTE,
        mode="in_person" if away else "remote", prep_at=_NOW - 45 * _MINUTE,
        leave_at=_NOW - 35 * _MINUTE if away else None,
        journey_end_at=_NOW - 15 * _MINUTE if away else None,
    )
    sources = (replace(_SOURCE, commitments=(prior, _SHIFT)),)
    store = SnapshotStore(clock, validate_document=document_validator(), read_context=lambda: _HOME)
    today = store.publish(_ZONE, sources, context=_HOME)
    plan = store.read_plan()
    assert plan is not None
    evidence = companion.from_today(today, plan, sources)
    assert evidence is not None
    request = _activity("today", str(json.loads(plan.body)["revision"]))
    request["earliest_start"] = prior.end_at.isoformat()
    policy = TravelPolicy("origin", _SHIFT.occurrence_id, 0)
    prepared = prepare_assessment(request, replace(evidence, policy=policy), clock(),
                                  lambda a, b, ready: ready + 10 * _MINUTE)
    assert assess(request, prepared, clock())["grade"] == grade


def test_assessment_requires_worker_and_expires_with_timeline_not_plan(
    reader: Companion, clock: _Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    before = _schedule(reader.store)
    version = str(json.loads(before[1])["revision"])
    request = _activity("today", version)
    prepare = Mock(side_effect=_prepare)
    monkeypatch.setattr(activity_worker, "prepare", prepare)
    assert _http(reader, "assessment", request)["grade"] == "unknown"
    prepare.assert_not_called()
    reader._prepare(_config(tmp_path))
    result = _http(reader, "assessment", request)
    assert result["grade"] == "comfortable"
    assert result["version"] == version
    assert datetime.fromisoformat(result["expires_at"]) == _NOW + _MINUTE
    assert set(result) == {"source", "version", "expires_at", "grade", "components_seconds",
                           "status", "reasons"}
    clock.set(_NOW + _MINUTE)
    assert _http(reader, "assessment", request)["grade"] == "unknown"
    _http(reader, "journey-context", status=503)
    prepare.assert_called_once()
    assert _schedule(reader.store) == before  # Both envelopes still live.


@pytest.mark.parametrize("source", ["today", "outlook"])
def test_replacement_during_assessment_discards_even_a_verified_grade(
    reader: Companion, clock: _Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str,
) -> None:
    before = _schedule(reader.store)
    reader.publish_outlook(_FORECAST)
    version = str(json.loads(before[1])["revision"]) if source == "today" else _FORECAST.version
    request = _activity(source, version)
    monkeypatch.setattr(activity_worker, "prepare", _prepare)
    assert json.loads(reader.lookup(request, assessment=True))["grade"] == "unknown"
    reader._prepare(_config(tmp_path))
    grades: list[object] = []

    def replace_during_lookup(*args: Any) -> dict[str, object]:
        result = assess(*args)
        grades.append(result["grade"])
        clock.set(_NOW + timedelta(seconds=1))
        if source == "today":
            # An unchanged schedule can retain its revision under a new publication.
            snapshot = reader.store.publish(_ZONE, _SOURCES, context=_HOME)
            reader.publish_today(snapshot, _SOURCES)
        else:
            reader.publish_outlook(replace(_FORECAST, version="forecast-b", observed_at=clock()))
        return result

    monkeypatch.setattr(companion, "assess", replace_during_lookup)
    assert json.loads(reader.lookup(request, assessment=True))["grade"] == "unknown"
    assert grades == ["comfortable"]
    assert _schedule(reader.store)[1] == before[1]
    assert json.loads(reader.lookup(request, assessment=True))["grade"] == "unknown"
    assert grades == ["comfortable"]


@pytest.mark.parametrize("changed", [
    replace(_HOME, traveling=True, timezone="Europe/London"),
    replace(_HOME, rearm_pending=True), replace(_HOME, generation="home-b"),
])
def test_context_change_retires_both_publications(
    reader: Companion, context: Mock, changed: SnapshotContext,
) -> None:
    reader.publish_outlook(_FORECAST)
    assert reader.outlook() and reader.journey()
    context.return_value = changed
    assert reader.outlook() is None and reader.journey() is None
    context.return_value = _HOME
    assert reader.outlook() is None and reader.journey() is None


@pytest.mark.parametrize("change", ["replacement", "missing", "worker_start"])
def test_config_revocation_is_permanent_for_companion_only(
    reader: Companion, clock: _Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    original = tmp_path / "startup.toml"
    original.write_text("[home_assistant]\nenabled = true\n", encoding="utf-8")
    path = tmp_path / "config.toml"
    path.symlink_to(original)
    policy = CompanionPolicy(path)
    config = _config(tmp_path)
    before = _schedule(reader.store)
    today = reader.store.read()
    assert today is not None
    guarded = Companion(reader.store, clock, journey_context=True, policy_current=policy)
    provider = Mock(side_effect=AssertionError("revoked provider access"))
    monkeypatch.setattr(companion, "collect_outlook", provider)
    monkeypatch.setattr(activity_worker, "prepare", provider)
    ha = Mock()
    monkeypatch.setattr(JourneyContext, "refresh", ha)
    try:
        guarded.publish_today(today, _SOURCES)
        guarded.publish_outlook(_FORECAST)
        guarded._refresh_journey(config)
        ha.assert_called_once()
        assert guarded.outlook() and guarded.journey()
        request = _activity("today", str(json.loads(before[1])["revision"]))
        assert _http(guarded, "assessment", request)["grade"] == "unknown"

        path.unlink()
        if change == "missing":
            # A live read must notice revocation without waiting for a worker.
            _http(guarded, "outlook", status=503)
        else:
            path.write_text("[home_assistant]\nenabled = false\n", encoding="utf-8")
            if change == "worker_start":
                # No refresh may begin on startup under a changed policy.
                guarded.start(config, {}, None)
                assert guarded._stop.wait(3)
            else:
                # A worker must check authorization even before the next client read.
                guarded._refresh_journey(config)
        guarded._prepare(config)
        assert guarded.outlook() is None and guarded.journey() is None

        # Restore the exact same file, not just identical contents on a new inode.
        path.unlink(missing_ok=True)
        path.symlink_to(original)
        assert not policy()
        guarded.publish_today(today, _SOURCES)
        guarded.publish_outlook(_FORECAST)
        guarded._refresh_journey(config)
        assert guarded.outlook() is None and guarded.journey() is None
        assert _schedule(reader.store) == before
    finally:
        guarded.close()
    ha.assert_called_once()
    provider.assert_not_called()


def test_failed_worker_does_not_renew_forecast_or_change_schedule(
    reader: Companion, clock: _Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    before = _schedule(reader.store)
    reader.publish_outlook(_FORECAST)
    attempted = Event()

    def fail(*args: Any) -> Outlook:
        attempted.set()
        raise TimeoutError("forecast unavailable")

    monkeypatch.setattr(companion, "collect_outlook", fail)
    monkeypatch.setattr(JourneyContext, "refresh", Mock())
    reader.start(_config(tmp_path), {}, None)
    assert attempted.wait(3)
    body = reader.outlook()
    assert body and datetime.fromisoformat(json.loads(body)["expires_at"]) == _FORECAST.expires_at
    clock.set(_FORECAST.expires_at)
    assert reader.outlook() is None
    assert _schedule(reader.store) == before
