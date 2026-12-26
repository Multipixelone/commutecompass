"""One-time creation of the flexible blocks calendar, run by an operator."""

import json
from pathlib import Path

import httpx

from commutecompass.calendar_client import BLOCKS_SCOPE
from commutecompass.http_logging import sensitive_http_logging

from .block_request import is_timezone
from .upstream import calendar_token, read_json, request_json

SUMMARY = "Flexible blocks"
# Also identifies the calendar after someone renames it.
DESCRIPTION = "Time set aside for chosen activities. Created by CommuteCompass."
_API = "https://www.googleapis.com/calendar/v3"
_MAX_PAGES = 20


class BlocksCalendarError(RuntimeError):
    """A message for the operator. ``retry`` marks a failure that may pass."""

    def __init__(self, message: str, *, retry: bool = False) -> None:
        super().__init__(message)
        self.retry = retry


def create_blocks_calendar(token_path: Path, timezone: str) -> str:
    """Create the calendar and return its ID, unless one seems to exist.

    Google takes no client-chosen ID here, so a retry after a lost reply relies on
    the account's calendar list. That misses a calendar removed from the list, one
    whose name and description were both changed, one on another account, or one so
    new that the list does not show it yet.
    """
    if not is_timezone(timezone):
        raise BlocksCalendarError("unknown time zone.")
    try:
        token = read_json(token_path)
        scopes = token.get("scopes") if isinstance(token, dict) else None
    except (OSError, ValueError):
        raise BlocksCalendarError("cannot read the token. Run `commutecompass oauth`.") from None
    if not isinstance(scopes, list) or BLOCKS_SCOPE not in scopes:
        raise BlocksCalendarError(
            "permission to create calendars is missing. Run `commutecompass oauth` and allow it."
        )
    with sensitive_http_logging(), httpx.Client(
        timeout=10.0, trust_env=False, follow_redirects=False,
    ) as client:
        try:
            headers = {"Authorization": f"Bearer {calendar_token(client, token_path)}"}
            existing = _existing(client, headers)
        except (httpx.HTTPError, OSError, TypeError, ValueError):
            raise BlocksCalendarError(
                "could not check for an existing calendar. Nothing created.", retry=True,
            ) from None
        if existing:
            raise BlocksCalendarError(
                f'a "{SUMMARY}" calendar already exists. Nothing created. If this command made '
                "it, set today.blocks_calendar_id to its ID: " + ", ".join(existing)
            )
        try:
            created = request_json(client, "POST", f"{_API}/calendars", headers=headers, json={
                "summary": SUMMARY, "description": DESCRIPTION, "timeZone": timezone,
            })
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise BlocksCalendarError(
                    f"Google refused (HTTP {exc.response.status_code}). Nothing created."
                ) from None
            created = None
        except (httpx.HTTPError, ValueError):
            created = None
    calendar_id = created.get("id") if isinstance(created, dict) else None
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise BlocksCalendarError(
            "no usable reply, so the calendar may exist. Wait a minute, look in Google "
            "Calendar, then run this again; it checks first.", retry=True,
        )
    return calendar_id


def _existing(client: httpx.Client, headers: dict[str, str]) -> list[str]:
    found: list[str] = []
    params = {"maxResults": "250", "showHidden": "true"}
    for _ in range(_MAX_PAGES):
        page = request_json(
            client, "GET", f"{_API}/users/me/calendarList", params=params, headers=headers,
        )
        items = page.get("items", []) if isinstance(page, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("invalid calendar list")
        found.extend(
            json.dumps(item.get("id")) for item in items
            if item.get("summary") == SUMMARY or item.get("description") == DESCRIPTION
        )
        token = page.get("nextPageToken")
        if token is None:
            return found
        if not isinstance(token, str) or not token:
            raise ValueError("invalid calendar list page token")
        params["pageToken"] = token
    raise ValueError("too many calendar list pages")
