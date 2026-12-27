"""Tests for calendar_client module."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import pytest
import requests
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

from commutecompass.calendar_client import AuthError, CalendarClient, CalendarFetchError
from commutecompass.format import format_prep_ping
from commutecompass.models import CalendarSpec, Plan
from commutecompass.timeutil import NYC_TZ

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def make_aware(dt: datetime) -> datetime:
    """Make a datetime timezone-aware (UTC)."""
    return dt.replace(tzinfo=UTC)


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def client_secret_json() -> str:
    """Return a valid OAuth client secret JSON string."""
    return json.dumps({
        "installed": {
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    })


@pytest.fixture
def token_path(tmp_path: Path) -> Path:
    """Return a path within a temporary directory for token storage."""
    return tmp_path / "google_token.json"


@pytest.fixture
def calendar_specs() -> list[CalendarSpec]:
    """Return a list of CalendarSpec objects for testing."""
    return [
        CalendarSpec(id="cal-theatre", name="Theatre", enabled=True),
        CalendarSpec(id="cal-school", name="School", enabled=True),
        CalendarSpec(id="cal-personal", name="Personal", enabled=False),
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Token persistence tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content", ["not JSON private-token", "[]", "null", "{}"])
def test_corrupt_token_raises_safe_auth_error(
    token_path: Path, client_secret_json: str, content: str,
) -> None:
    token_path.write_text(content)
    client = CalendarClient(token_path=token_path, client_secret_json=client_secret_json)
    with pytest.raises(AuthError, match="commutecompass oauth") as exc:
        client._load_credentials()
    assert "private-token" not in str(exc.value)
    assert content not in str(exc.value)


def test_unreadable_token_raises_auth_error(token_path: Path, client_secret_json: str) -> None:
    token_path.mkdir()
    client = CalendarClient(token_path=token_path, client_secret_json=client_secret_json)
    with pytest.raises(AuthError, match="commutecompass oauth"):
        client._load_credentials()


def test_token_not_found_raises_auth_error(client_secret_json: str, token_path: Path) -> None:
    """Loading credentials when token file is missing raises AuthError."""
    client = CalendarClient(client_secret_json, token_path)
    with pytest.raises(AuthError, match="Token not found"):
        client._load_credentials()


def test_saved_credentials_have_restricted_permissions(
    client_secret_json: str, token_path: Path
) -> None:
    """Saved tokens should have mode 0600."""
    client = CalendarClient(client_secret_json, token_path)
    mock_creds = MagicMock()
    mock_creds.to_json.return_value = json.dumps({
        "token": "ya29.test",
        "refresh_token": "refresh-token-value",
        "client_id": "test-client-id",
        "client_secret": "test-client-secret",
    })

    with patch("commutecompass.calendar_client.InstalledAppFlow") as mock_flow_class:
        mock_flow_instance = MagicMock()
        mock_flow_instance.run_local_server.return_value = mock_creds
        mock_flow_class.from_client_config.return_value = mock_flow_instance
        client.authorize_interactive()

    mode = token_path.stat().st_mode & 0o777
    assert mode == 0o600


@pytest.mark.parametrize("existing", [False, True])
def test_save_credentials_atomic_private_file(
    client_secret_json: str, token_path: Path, existing: bool,
) -> None:
    old_bytes = b"synthetic-old-credentials"
    new_bytes = b'{"token": "synthetic-new-token"}'
    if existing:
        token_path.write_bytes(old_bytes)
        token_path.chmod(0o666)
    client = CalendarClient(client_secret_json, token_path)
    creds = MagicMock()
    creds.to_json.return_value = new_bytes.decode()
    create_temp = tempfile.NamedTemporaryFile
    replace = os.replace
    created: list[Path] = []

    def private_temp(*args: Any, **kwargs: Any) -> Any:
        stream = create_temp(*args, **kwargs)
        path = Path(stream.name)
        created.append(path)
        assert path.parent == token_path.parent
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.read_bytes() == b""
        return stream

    def replace_after_sync(src: str | Path, dst: str | Path) -> None:
        assert sync.call_count == 1
        assert Path(src).read_bytes() == new_bytes
        assert Path(src).stat().st_mode & 0o777 == 0o600
        assert Path(dst) == token_path
        if existing:
            assert token_path.read_bytes() == old_bytes
        else:
            assert not token_path.exists()
        replace(src, dst)

    previous_umask = os.umask(0)
    try:
        with (
            patch("tempfile.NamedTemporaryFile", side_effect=private_temp),
            patch("commutecompass.calendar_client.os.fsync", wraps=os.fsync) as sync,
            patch("commutecompass.calendar_client.os.replace", side_effect=replace_after_sync),
        ):
            client._save_credentials(creds)
    finally:
        os.umask(previous_umask)

    assert len(created) == 1
    assert token_path.read_bytes() == new_bytes
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert list(token_path.parent.iterdir()) == [token_path]


@pytest.mark.parametrize("stage", ["write", "flush", "fsync", "replace"])
@pytest.mark.parametrize("existing", [False, True])
def test_save_credentials_failure_preserves_old_file(
    client_secret_json: str, token_path: Path, stage: str, existing: bool,
) -> None:
    old_bytes = b"synthetic-old-credentials"
    if existing:
        token_path.write_bytes(old_bytes)
        token_path.chmod(0o640)
    client = CalendarClient(client_secret_json, token_path)
    creds = MagicMock()
    creds.to_json.return_value = '{"token": "synthetic-new-token"}'
    create_temp = tempfile.NamedTemporaryFile

    def failing_temp(*args: Any, **kwargs: Any) -> Any:
        stream = create_temp(*args, **kwargs)
        wrapped = MagicMock(wraps=stream)
        wrapped.name = stream.name
        wrapped.__enter__.return_value = wrapped
        wrapped.__exit__.side_effect = stream.__exit__
        if stage == "write":
            def partial_write(_data: str) -> None:
                stream.write("partial-synthetic-data")
                raise OSError("simulated credential write failure")
            wrapped.write.side_effect = partial_write
        elif stage == "flush":
            wrapped.flush.side_effect = OSError("simulated credential flush failure")
        return wrapped

    with (
        patch("tempfile.NamedTemporaryFile", side_effect=failing_temp),
        patch("commutecompass.calendar_client.os.fsync", wraps=os.fsync) as sync,
        patch("commutecompass.calendar_client.os.replace", wraps=os.replace) as replace_mock,
    ):
        if stage == "fsync":
            sync.side_effect = OSError("simulated credential fsync failure")
        elif stage == "replace":
            replace_mock.side_effect = OSError("simulated credential replace failure")
        with pytest.raises(OSError, match="simulated credential"):
            client._save_credentials(creds)

    if existing:
        assert token_path.read_bytes() == old_bytes
        assert token_path.stat().st_mode & 0o777 == 0o640
    else:
        assert not token_path.exists()
    assert list(token_path.parent.iterdir()) == ([token_path] if existing else [])


# ─────────────────────────────────────────────────────────────────────────────
# authorize_interactive
# ─────────────────────────────────────────────────────────────────────────────

def test_authorize_interactive_saves_token(
    client_secret_json: str, token_path: Path
) -> None:
    """authorize_interactive should save a usable token to disk."""
    client = CalendarClient(client_secret_json, token_path)

    mock_creds = MagicMock()
    mock_creds.to_json.return_value = json.dumps({
        "token": "ya29.a0AfH6SMBx",
        "refresh_token": "refresh-token-value",
        "client_id": "test-client-id",
        "client_secret": "test-client-secret",
    })

    with patch("commutecompass.calendar_client.InstalledAppFlow") as mock_flow_class:
        mock_flow_instance = MagicMock()
        mock_flow_instance.run_local_server.return_value = mock_creds
        mock_flow_class.from_client_config.return_value = mock_flow_instance

        client.authorize_interactive()

    mock_flow_instance.run_local_server.assert_called_once_with(port=0)
    assert token_path.exists()


_READ = "https://www.googleapis.com/auth/calendar.readonly"
_BLOCKS = "https://www.googleapis.com/auth/calendar.app.created"


def _google_replies(monkeypatch: pytest.MonkeyPatch, **reply: object) -> list[dict[str, list[str]]]:
    """Answer every token request offline; return the forms that were sent."""
    forms: list[dict[str, list[str]]] = []

    def send(_self: object, request: requests.PreparedRequest, **_: object) -> requests.Response:
        assert request.url == "https://oauth2.googleapis.com/token"
        body = request.body
        assert isinstance(body, (bytes, str))
        forms.append(parse_qs(body.decode() if isinstance(body, bytes) else body))
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response._content = json.dumps({
            "access_token": "synthetic-new", "expires_in": 3600, "token_type": "Bearer", **reply,
        }).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return forms


# Catches: naming a scope the saved token was never granted, which can fail the refresh
# and stop schedules and alarms after an upgrade.
@pytest.mark.parametrize("saved", [
    {"scopes": [_READ]}, {"scopes": _READ}, {}, {"scopes": [_READ, _BLOCKS]},
], ids=["read-only", "read-only-text", "no-saved-scopes", "both"])
def test_saved_token_refreshes_with_only_its_own_scopes(
    client_secret_json: str, token_path: Path, monkeypatch: pytest.MonkeyPatch,
    saved: dict[str, object],
) -> None:
    fields = {"refresh_token": "synthetic-refresh", "client_id": "synthetic",
              "client_secret": "synthetic", "token": "synthetic-old"}
    expired = {"expiry": "2020-01-01T00:00:00Z"}
    token_path.write_text(json.dumps({**fields, **saved, **expired}))
    forms = _google_replies(monkeypatch)
    granted = {_READ, _BLOCKS} if len(saved.get("scopes", "")) == 2 else {_READ}  # type: ignore[arg-type]
    for _ in range(2):  # The second pass refreshes what the first one saved.
        creds = CalendarClient(client_secret_json, token_path)._load_credentials()
        assert creds.token == "synthetic-new"
        stored = json.loads(token_path.read_text())
        assert stored["refresh_token"] == "synthetic-refresh"
        assert set(stored.get("scopes") or []) == (granted if saved else set())
        token_path.write_text(json.dumps({**stored, **expired}))
    assert len(forms) == 2
    for form in forms:
        assert set(" ".join(form.get("scope", [])).split()) == (granted if saved else set())


# Catches: a sign-in that can no longer read calendars replacing one that can, or a
# token recorded with permissions the user declined. Uses the real OAuth libraries,
# which by default raise when Google grants less than was asked.
@pytest.mark.parametrize(("reply", "recorded"), [
    ({"scope": f"{_BLOCKS} {_READ}"}, {_READ, _BLOCKS}), ({}, {_READ, _BLOCKS}),
    ({"scope": _READ}, {_READ}), ({"scope": _BLOCKS}, None),
    ({"scope": f"{_READ} {_BLOCKS}", "refresh_token": None}, None),
], ids=["both", "both-implied", "read-only", "no-read", "no-refresh-token"])
def test_sign_in_records_granted_scopes_and_never_loses_read_access(
    client_secret_json: str, token_path: Path, monkeypatch: pytest.MonkeyPatch,
    reply: dict[str, object], recorded: set[str] | None,
) -> None:
    working = json.dumps({"refresh_token": "synthetic-old", "scopes": [_READ]})
    token_path.write_text(working)
    _google_replies(monkeypatch, **{"refresh_token": "synthetic-refresh", **reply})
    asked: list[str] = []

    def consent(flow: Any, port: int) -> Any:
        asked.extend(flow.oauth2session.scope)
        flow.redirect_uri = "http://localhost/"
        flow.fetch_token(code="synthetic")
        return flow.credentials

    monkeypatch.setattr(InstalledAppFlow, "run_local_server", consent)
    client = CalendarClient(client_secret_json, token_path)
    if recorded is None:
        with pytest.raises(AuthError):
            client.authorize_interactive()
        assert token_path.read_text() == working
    else:
        assert client.authorize_interactive() == (_BLOCKS in recorded)
        stored = json.loads(token_path.read_text())
        assert set(stored["scopes"]) == recorded
        assert stored["refresh_token"] == "synthetic-refresh"
    assert set(asked) == {_READ, _BLOCKS}


# ─────────────────────────────────────────────────────────────────────────────
# fetch_events — cancelled / all-day skip behavior
# ─────────────────────────────────────────────────────────────────────────────

def _build_mock_service(items: list[dict[str, Any]]) -> MagicMock:
    """Build a fully-mocked Google Calendar service."""
    service = MagicMock()

    # Shared events list response
    events_list_mock = MagicMock()
    events_list_mock.execute.return_value = {"items": items, "nextPageToken": None}
    events_list_mock.list.return_value = events_list_mock

    service.events.return_value.list.return_value = events_list_mock
    service.events.return_value.list.return_value.execute.return_value = {
        "items": items,
        "nextPageToken": None,
    }

    return service


@pytest.mark.parametrize("response", [
    None, 42, "private-response", [],
    {"items": None}, {"items": 42}, {"items": "private-items"},
    {"items": {"private-event": {}}},
])
def test_fetch_events_rejects_malformed_containers(
    client_secret_json: str, token_path: Path, response: Any,
) -> None:
    client = CalendarClient(client_secret_json, token_path)
    service = MagicMock()
    service.events.return_value.list.return_value.execute.return_value = response
    with (
        patch.object(client, "_build_service", return_value=service),
        pytest.raises(CalendarFetchError, match="Invalid calendar response") as exc,
    ):
        client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            make_aware(datetime(2026, 5, 8)), make_aware(datetime(2026, 5, 9)),
        )
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("response", [{}, {"items": []}])
def test_fetch_events_accepts_empty_containers(
    client_secret_json: str, token_path: Path, response: dict[str, Any],
) -> None:
    client = CalendarClient(client_secret_json, token_path)
    service = MagicMock()
    service.events.return_value.list.return_value.execute.return_value = response
    with patch.object(client, "_build_service", return_value=service):
        assert client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            make_aware(datetime(2026, 5, 8)), make_aware(datetime(2026, 5, 9)),
        ) == []


@pytest.mark.parametrize("later_calendar", [False, True])
@pytest.mark.parametrize("invalid_page", [None, {"items": None}, {"items": "bad"}])
def test_fetch_events_rejects_partial_results(
    client_secret_json: str, token_path: Path, later_calendar: bool, invalid_page: Any,
) -> None:
    client = CalendarClient(client_secret_json, token_path)
    first_page = {
        "items": [{
            "id": "valid-event",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        }],
        "nextPageToken": None if later_calendar else "page-2",
    }
    service = MagicMock()
    service.events.return_value.list.return_value.execute.side_effect = [first_page, invalid_page]
    calendars = [CalendarSpec(id="cal-1", name="First")]
    if later_calendar:
        calendars.append(CalendarSpec(id="cal-2", name="Second"))
    with (
        patch.object(client, "_build_service", return_value=service),
        pytest.raises(CalendarFetchError, match="Invalid calendar response"),
    ):
        client.fetch_events(
            calendars, make_aware(datetime(2026, 5, 8)), make_aware(datetime(2026, 5, 9)),
        )
    calls = service.events.return_value.list.call_args_list
    assert len(calls) == 2
    assert calls[1].kwargs["calendarId"] == ("cal-2" if later_calendar else "cal-1")
    assert calls[1].kwargs["pageToken"] == (None if later_calendar else "page-2")


@pytest.mark.parametrize("invalid_fields", [
    {"id": None},
    {"id": ""},
    {"start": {"dateTime": "private-invalid-time"}},
    {"end": {}},
    {"end": {"dateTime": 123}},
    {"start": None},
    {"start": {"dateTime": "2026-05-08T10:00:00", "timeZone": "Invalid/Zone"}},
])
def test_fetch_events_skips_malformed_items_in_mixed_batch(
    client_secret_json: str, token_path: Path, caplog: pytest.LogCaptureFixture,
    invalid_fields: dict[str, Any],
) -> None:
    times = {
        "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
        "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
    }
    malformed = {
        **times, "id": "bad-event", "summary": "private-title",
        "location": "private-location", **invalid_fields,
    }
    if invalid_fields == {"id": None}:
        del malformed["id"]
    items = [{**times, "id": "valid-before"}, malformed, {**times, "id": "valid-after"}]
    client = CalendarClient(client_secret_json, token_path)
    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 8)),
            end=make_aware(datetime(2026, 5, 9)),
        )
    assert [event.id for event in events] == ["valid-before", "valid-after"]
    assert "Skipping malformed calendar event at index=1" in caplog.text
    for private_value in ("private-title", "private-location", "private-invalid-time", "Invalid/Zone"):
        assert private_value not in caplog.text


def test_fetch_events_skips_cancelled(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Cancelled events must be excluded from results."""
    items = [
        {
            "id": "event-active",
            "status": "confirmed",
            "summary": "Active Rehearsal",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T12:00:00+00:00"},
        },
        {
            "id": "event-cancelled",
            "status": "cancelled",
            "summary": "Cancelled Rehearsal",
            "start": {"dateTime": "2026-05-08T14:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T16:00:00+00:00"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-theatre", name="Theatre", enabled=True)],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 1
    assert events[0].id == "event-active"
    assert events[0].title == "Active Rehearsal"


def test_fetch_events_skips_all_day(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Events with no dateTime (all-day) must be excluded from results."""
    items = [
        {
            "id": "event-timed",
            "status": "confirmed",
            "summary": "Morning Class",
            "start": {"dateTime": "2026-05-08T09:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        },
        {
            "id": "event-all-day",
            "status": "confirmed",
            "summary": "All-Day Rehearsal",
            "start": {"date": "2026-05-08"},
            "end": {"date": "2026-05-09"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-theatre", name="Theatre", enabled=True)],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 1
    assert events[0].id == "event-timed"


def test_fetch_events_flags_virtual_only(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Video-call events with no physical location are flagged virtual."""
    times = {
        "start": {"dateTime": "2026-05-08T14:00:00+00:00"},
        "end": {"dateTime": "2026-05-08T15:00:00+00:00"},
    }
    items = [
        {"id": "meet-only", "summary": "Therapy",
         "hangoutLink": "https://meet.google.com/abc-defg-hij", **times},
        {"id": "url-location", "summary": "Call",
         "location": "https://zoom.us/j/123456", **times},
        {"id": "meet-location", "summary": "Call",
         "location": "https://meet.google.com/abc-defg-hij", **times},
        {"id": "venue-url", "summary": "Concert",
         "location": "https://venue.example.org/events/123", **times},
        {"id": "map-url", "summary": "Visit",
         "location": "https://www.google.com/maps/place/Example+Hall", **times},
        {"id": "teams-virtual", "summary": "Call",
         "location": "Microsoft Teams (virtual)", **times},
        {"id": "teams-meeting", "summary": "Call",
         "location": "Microsoft Teams Meeting", **times},
        {"id": "phone-call", "summary": "Call", "location": "Phone call", **times},
        {"id": "teams-hybrid", "summary": "Hybrid",
         "location": "Microsoft Teams Meeting; 200 Example St, New York, NY 10001", **times},
        {"id": "platform-in-venue-name", "summary": "Recording",
         "location": "Zoom Recording Studio", **times},
        {"id": "hybrid", "summary": "Hybrid", "location": "1 Main St, Brooklyn, NY",
         "hangoutLink": "https://meet.google.com/xyz", **times},
        {"id": "no-location", "summary": "Plain", **times},
    ]

    client = CalendarClient(client_secret_json, token_path)
    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-personal", name="Personal", enabled=True)],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert {e.id: e.virtual for e in events} == {
        "meet-only": True,
        "url-location": True,
        "meet-location": True,
        "venue-url": False,
        "map-url": False,
        "teams-virtual": True,
        "teams-meeting": True,
        "phone-call": True,
        "teams-hybrid": False,
        "platform-in-venue-name": False,
        "hybrid": False,
        "no-location": False,
    }


def test_fetch_events_skips_disabled_calendars(
    client_secret_json: str,
    token_path: Path,
    calendar_specs: list[CalendarSpec],
) -> None:
    """Disabled calendars must be skipped."""
    items = [
        {
            "id": "event-from-disabled",
            "status": "confirmed",
            "summary": "Should Not Appear",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T12:00:00+00:00"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            calendar_specs,
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    # calendar_specs[2] is disabled (Personal). Only Theatre and School are enabled.
    # The mock returns the same items regardless of calendarId, so we just verify
    # that events were fetched (calendar_id will match first enabled calendar in list).
    assert all(e.calendar_id in ("cal-theatre", "cal-school") for e in events)


# ─────────────────────────────────────────────────────────────────────────────
# fetch_events — event mapping
# ─────────────────────────────────────────────────────────────────────────────

def test_fetch_events_maps_all_fields(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """All fields of an Event should be populated from the API response."""
    items = [
        {
            "id": "event-1",
            "recurringEventId": "class-series",
            "status": "confirmed",
            "summary": "Example Class",
            "location": "200 Example St, New York, NY 10001",
            "start": {"dateTime": "2026-05-08T09:30:00+00:00"},
            "end": {"dateTime": "2026-05-08T12:00:00+00:00"},
        },
    ]

    cal_specs = [CalendarSpec(id="theatre-calendar@example.com", name="Theatre")]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            cal_specs,
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 1
    event = events[0]
    assert event.id == "event-1"
    assert event.recurring_event_id == "class-series"
    assert event.calendar_id == "theatre-calendar@example.com"
    assert event.calendar_name == "Theatre"
    assert event.title == "Example Class"
    assert event.location_raw == "200 Example St, New York, NY 10001"
    assert event.location_resolved is None
    assert event.mode_override is None


def test_fetch_events_uses_display_title_only_for_configured_calendar(
    client_secret_json: str,
    token_path: Path,
) -> None:
    raw_title = "Quarterly Inventory"
    items = [{
        "id": "event-1",
        "summary": raw_title,
        "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
        "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
    }]
    calendars = [
        CalendarSpec(id="work-cal", name="Staff Rota", display_title="Work"),
        CalendarSpec(id="other-cal", name="Other"),
    ]
    client = CalendarClient(client_secret_json, token_path)

    # The same summary on both calendars isolates the calendar-level setting.
    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            calendars,
            start=make_aware(datetime(2026, 5, 8)),
            end=make_aware(datetime(2026, 5, 9)),
        )

    by_calendar = {event.calendar_id: event for event in events}
    work_event = by_calendar["work-cal"]
    work_message = format_prep_ping(Plan(event=work_event))
    assert work_event.title == raw_title
    assert "Work" in work_message
    assert raw_title not in work_message

    other_event = by_calendar["other-cal"]
    assert other_event.title == raw_title
    other_message = format_prep_ping(Plan(event=other_event))
    assert raw_title in other_message
    assert "Work" not in other_message


def test_fetch_events_defaults_title_when_missing(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Events without a summary should get '(No title)' as title."""
    items = [
        {
            "id": "event-no-title",
            "status": "confirmed",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 1
    assert events[0].title == "(No title)"


def test_fetch_events_handles_pagination(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Multiple pages of events should all be collected."""
    page1 = [
        {
            "id": f"page1-event-{i}",
            "status": "confirmed",
            "summary": f"Event {i}",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        }
        for i in range(3)
    ]
    page2 = [
        {
            "id": f"page2-event-{i}",
            "status": "confirmed",
            "summary": f"Event {i+3}",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        }
        for i in range(2)
    ]

    service = MagicMock()

    def list_side_effect(**kwargs: Any) -> Any:
        req = MagicMock()
        if kwargs.get("pageToken") == "token-page-2":
            req.execute.return_value = {"items": page2, "nextPageToken": None}
        else:
            req.execute.return_value = {
                "items": page1,
                "nextPageToken": "token-page-2",
            }
        return req

    service.events.return_value.list.side_effect = list_side_effect

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=service):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 5
    ids = {e.id for e in events}
    assert "page1-event-0" in ids
    assert "page2-event-0" in ids


def test_fetch_events_empty_response(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """An empty items list should return an empty events list."""
    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service([])):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert events == []


# ─────────────────────────────────────────────────────────────────────────────
# AuthError semantics
# ─────────────────────────────────────────────────────────────────────────────

def test_refresh_error_raises_auth_error(client_secret_json: str, token_path: Path) -> None:
    """A RefreshError from google-auth should be wrapped as AuthError."""
    from google.auth.exceptions import RefreshError as GoogleRefreshError

    # Write an expired token to disk so _load_credentials attempts refresh
    token_data = json.dumps({
        "token": "expired-token",
        "refresh_token": "refresh-token",
        "client_id": "test-client-id",
        "client_secret": "test-client-secret",
        "expiry": "1970-01-01T00:00:00Z",
    })
    token_path.write_text(token_data)

    client = CalendarClient(client_secret_json, token_path)

    with patch("commutecompass.calendar_client.Credentials.from_authorized_user_info") as mock_from_info:
        mock_creds = MagicMock()
        mock_creds.expired = True
        mock_from_info.return_value = mock_creds

        with (
            patch.object(mock_creds, "refresh", side_effect=GoogleRefreshError("Token expired")),  # type: ignore[no-untyped-call]
            pytest.raises(AuthError, match="Token refresh failed"),
        ):
            client._load_credentials()


# ─────────────────────────────────────────────────────────────────────────────
# Multiple calendar support
# ─────────────────────────────────────────────────────────────────────────────

def test_fetch_events_queries_multiple_calendars(client_secret_json: str, token_path: Path) -> None:
    """Each enabled calendar should be queried separately."""
    cal_theatre = CalendarSpec(id="theatre-cal", name="Theatre", enabled=True)
    cal_school = CalendarSpec(id="school-cal", name="School", enabled=True)

    theatre_event = {
        "id": "theatre-event",
        "status": "confirmed",
        "summary": "Rehearsal",
        "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
        "end": {"dateTime": "2026-05-08T12:00:00+00:00"},
    }
    school_event = {
        "id": "school-event",
        "status": "confirmed",
        "summary": "Class",
        "start": {"dateTime": "2026-05-08T14:00:00+00:00"},
        "end": {"dateTime": "2026-05-08T15:00:00+00:00"},
    }

    service = MagicMock()

    # Return different events depending on which calendar was requested
    def list_side_effect(**kwargs: Any) -> Any:
        calendar_id = kwargs.get("calendarId", "")
        req = MagicMock()
        if calendar_id == "theatre-cal":
            req.execute.return_value = {"items": [theatre_event], "nextPageToken": None}
        elif calendar_id == "school-cal":
            req.execute.return_value = {"items": [school_event], "nextPageToken": None}
        else:
            req.execute.return_value = {"items": [], "nextPageToken": None}
        return req

    service.events.return_value.list.side_effect = list_side_effect

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=service):
        events = client.fetch_events(
            [cal_theatre, cal_school],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 2
    ids = {e.id for e in events}
    assert "theatre-event" in ids
    assert "school-event" in ids


def test_fetch_events_location_raw_optional(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """Events without a location field should have location_raw = None."""
    items = [
        {
            "id": "event-no-location",
            "status": "confirmed",
            "summary": "Private Meeting",
            "start": {"dateTime": "2026-05-08T10:00:00+00:00"},
            "end": {"dateTime": "2026-05-08T11:00:00+00:00"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 8, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 8, 23, 59, 59)),
        )

    assert len(events) == 1
    assert events[0].location_raw is None
    assert events[0].recurring_event_id is None


# ─────────────────────────────────────────────────────────────────────────────
# Timezone conversion tests
# ─────────────────────────────────────────────────────────────────────────────

def test_fetch_events_converts_explicit_offset_to_nyc(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """An event with an explicit offset in dateTime must be converted to NYC wall time.

    2026-05-09T14:00:00+01:00  →  09:00 America/New_York (EDT, UTC-4)
    """
    items = [
        {
            "id": "event-offset",
            "status": "confirmed",
            "summary": "Offset Event",
            "start": {"dateTime": "2026-05-09T14:00:00+01:00"},
            "end": {"dateTime": "2026-05-09T16:00:00+01:00"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 9, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 9, 23, 59, 59)),
        )

    assert len(events) == 1
    # 14:00+01:00 == 13:00 UTC; in NYC (EDT, UTC-4) that is 09:00
    assert events[0].start == datetime(2026, 5, 9, 9, 0, tzinfo=NYC_TZ)
    assert events[0].end == datetime(2026, 5, 9, 11, 0, tzinfo=NYC_TZ)


def test_fetch_events_converts_naive_datetime_with_timezone_field_to_nyc(
    client_secret_json: str,
    token_path: Path,
) -> None:
    """A naive dateTime with a separate timeZone field must be converted to NYC.

    dateTime=14:00, timeZone=Europe/London (BST=UTC+1 in May)
      → 13:00 UTC → 09:00 America/New_York (EDT, UTC-4)
    """
    items = [
        {
            "id": "event-tz-field",
            "status": "confirmed",
            "summary": "TZ Field Event",
            "start": {"dateTime": "2026-05-09T14:00:00", "timeZone": "Europe/London"},
            "end": {"dateTime": "2026-05-09T16:00:00", "timeZone": "Europe/London"},
        },
    ]

    client = CalendarClient(client_secret_json, token_path)

    with patch.object(client, "_build_service", return_value=_build_mock_service(items)):
        events = client.fetch_events(
            [CalendarSpec(id="cal-1", name="Test")],
            start=make_aware(datetime(2026, 5, 9, 0, 0, 0)),
            end=make_aware(datetime(2026, 5, 9, 23, 59, 59)),
        )

    assert len(events) == 1
    # 14:00 BST (UTC+1) = 13:00 UTC = 09:00 EDT in NYC
    assert events[0].start == datetime(2026, 5, 9, 9, 0, tzinfo=NYC_TZ)
    assert events[0].end == datetime(2026, 5, 9, 11, 0, tzinfo=NYC_TZ)