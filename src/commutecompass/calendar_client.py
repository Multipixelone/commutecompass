"""Google Calendar client with OAuth authentication."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

from commutecompass.models import CalendarSpec, Event
from commutecompass.timeutil import to_nyc

if TYPE_CHECKING:
    import googleapiclient.discovery  # type: ignore[import-untyped]


class AuthError(Exception):
    """Raised when OAuth refresh fails and user needs to re-authenticate."""


class CalendarFetchError(Exception):
    """Raised when a calendar page cannot be safely treated as a complete result."""


def calendar_occurrences(events: list[Event]) -> dict[tuple[str, str], Event]:
    """Deduplicate exact observations, never conflicting versions of an occurrence."""
    occurrences: dict[tuple[str, str], Event] = {}
    for event in events:
        key = (event.calendar_id, event.id)
        previous = occurrences.get(key)
        if previous is not None and (
            previous != event or previous.start.astimezone(UTC) != event.start.astimezone(UTC)
            or previous.end.astimezone(UTC) != event.end.astimezone(UTC)
        ):
            raise CalendarFetchError("Conflicting observations of a calendar occurrence")
        occurrences[key] = event
    return occurrences


_URL_RE = re.compile(r"^(?:https?://|www\.)\S+$", re.IGNORECASE)



def _is_join_url(value: str) -> bool:
    """Recognize provider join routes, not marketing pages or embedded links."""
    try:
        url = urlsplit("https://" + value if value.lower().startswith("www.") else value)
        host = url.hostname
        if not host or url.username is not None or url.port not in (None, 80, 443):
            return False
    except ValueError:  # Malformed authority or port in calendar text.
        return False
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", host):
        return False

    path = url.path.removesuffix("/")
    if host == "meet.google.com":
        return bool(re.fullmatch(r"/(?:[a-z]{3}-[a-z]{4}-[a-z]{3}|lookup/[\w-]+)", path))
    if host in ("zoom.us", "zoom.com", "zoomgov.com") or host.endswith(
        (".zoom.us", ".zoom.com", ".zoomgov.com")
    ):
        return bool(re.fullmatch(r"/(?:(?:j|s|w|wc/join)/[0-9]+|my/[\w.-]+|wc/[0-9]+/join)", path))
    if host in ("teams.microsoft.com", "teams.microsoft.us", "teams.cloud.microsoft",
                "teams.live.com"):
        return bool(re.fullmatch(r"/(?:l/meetup-join/[^/]+(?:/0)?|meet/[0-9]+)", path))
    if host == "webex.com" or host.endswith(".webex.com"):
        return bool(
            re.fullmatch(r"/(?:meet|join)/[\w.@-]+", path)
            or (re.fullmatch(r"/(?:[\w-]+/)?j\.php", path)
                and re.search(r"(?:^|&)MTID=[^&]+", url.query, re.IGNORECASE))
        )
    if host == "global.gotomeeting.com":
        return bool(re.fullmatch(r"/join/[0-9]+", path))
    if host in ("join.skype.com", "meet.jit.si", "meet.goto.com"):
        return bool(re.fullmatch(r"/[\w-]+", path))
    return False


# Whole-label remote locations ("Microsoft Teams Meeting", "Zoom", "Phone
# call", "Online").  Matched against the *entire* normalized part, never as a
# substring, so hybrids ("Teams; 200 Example St") and venue names that merely
# mention a platform stay physical.
_REMOTE_PLATFORM = (
    r"(?:microsoft teams|ms teams|teams|zoom|google meet|meet|google hangouts|hangouts"
    r"|cisco webex|webex|skype|facetime|whatsapp)"
)
_REMOTE_GENERIC = (
    r"(?:phone|telephone|phone call|conference call|video call"
    r"|online|virtual|remote)"
)
_REMOTE_SUFFIX = r"(?:meeting|call|video call|conference|virtual|online|only|link)"
_REMOTE_LABEL_RE = re.compile(
    rf"^(?:join )?(?:{_REMOTE_PLATFORM}|{_REMOTE_GENERIC})(?: {_REMOTE_SUFFIX})*$"
)


def _normalize_label(part: str) -> str:
    """Casefold, drop punctuation and collapse whitespace for label matching."""
    text = unicodedata.normalize("NFKC", part).casefold()
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


def is_remote_label(part: str) -> bool:
    """True if ``part`` is, in its entirety, a remote-meeting label or join URL."""
    stripped = part.strip()
    if not stripped:
        return False
    if _URL_RE.fullmatch(stripped):
        return _is_join_url(stripped)
    normalized = _normalize_label(stripped)
    return bool(normalized) and _REMOTE_LABEL_RE.match(normalized) is not None


def _is_virtual_only(item: dict[str, Any]) -> bool:
    """True if an event is a remote call with no physical location.

    Google Meet attachments arrive as ``hangoutLink``/``conferenceData`` while
    ``location`` stays empty; other providers paste the join URL or a label
    such as "Microsoft Teams Meeting" into ``location``.  Either way there is
    nowhere to travel to (the event is still planned, with a get-ready time
    but no commute).  Every separated part must be a recognized join URL or
    a whole remote label; any other part (a street address, a room) keeps the
    event physical even if it also has a call attached.
    """
    location = (item.get("location") or "").strip()
    parts = [part for part in re.split(r"[,;\n|]", location) if part.strip()]
    location_is_remote = bool(parts) and all(is_remote_label(part) for part in parts)
    if location and not location_is_remote:
        return False
    has_conference = bool(item.get("hangoutLink") or item.get("conferenceData"))
    return location_is_remote or has_conference


def _recurring_id(item: dict[str, Any]) -> str | None:
    """Return Google's ``recurringEventId`` when it is a non-empty string."""
    value = item.get("recurringEventId")
    return value if isinstance(value, str) and value.strip() else None



READ_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
# Covers only calendars this app creates, so every other calendar stays read-only.
BLOCKS_SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
# What a new sign-in asks for. Never load or refresh a saved token with this:
# Google can refuse a refresh that names a scope the token was not granted.
SCOPES = [READ_SCOPE, BLOCKS_SCOPE]


@contextmanager
def _partial_consent() -> Iterator[None]:
    """Let oauthlib return a token with fewer scopes than requested, not raise."""
    name = "OAUTHLIB_RELAX_TOKEN_SCOPE"
    previous = os.environ.get(name)
    os.environ[name] = "1"
    try:
        yield
    finally:
        if previous is None:
            del os.environ[name]
        else:
            os.environ[name] = previous


def _granted_scopes(creds: Credentials) -> list[str]:
    granted = creds.granted_scopes
    if isinstance(granted, str):
        return granted.split()
    if isinstance(granted, (list, tuple)):
        return [str(scope) for scope in granted]
    return list(SCOPES)  # OAuth omits the scope when it equals the request.


class CalendarClient:
    """Google Calendar API client with OAuth and event fetching."""

    def __init__(
        self, client_secret_json: str, token_path: Path | str, *, require_complete: bool = False,
    ) -> None:
        self.client_secret_json = client_secret_json
        self.token_path = Path(token_path)
        self.require_complete = require_complete
        self._creds: Credentials | None = None

    def _load_credentials(self) -> Credentials:
        """Load credentials from token file, if they exist."""
        if not self.token_path.exists():
            raise AuthError(
                f"Token not found at {self.token_path}. "
                "Run `commutecompass oauth` first."
            )

        try:
            creds_data = json.loads(self.token_path.read_text())
            if not isinstance(creds_data, dict):
                raise TypeError("token must be a JSON object")
            creds = cast(
                Credentials,
                # Uses the scopes saved with the token, or none.
                Credentials.from_authorized_user_info(creds_data),  # type: ignore[no-untyped-call]
            )
        except (OSError, ValueError, TypeError) as exc:
            raise AuthError(
                "Token file is unreadable or invalid. Please re-run `commutecompass oauth`."
            ) from exc

        if creds.expired:
            try:
                from google.auth.transport.requests import Request

                creds.refresh(Request())  # type: ignore[no-untyped-call]
                self._save_credentials(creds)
            except RefreshError as exc:
                raise AuthError(
                    "Token refresh failed. Please re-run `commutecompass oauth`."
                ) from exc

        return creds

    def _save_credentials(
        self, creds: Credentials, *, scopes: Sequence[str] | None = None,
    ) -> None:
        """Atomically replace credentials using a private, synced temporary file.

        ``scopes`` replaces the requested scopes google-auth would record.
        """
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        creds_data = creds.to_json()  # type: ignore[no-untyped-call]
        if scopes is not None:
            creds_data = json.dumps({**json.loads(creds_data), "scopes": list(scopes)})
        temp_path: Path | None = None
        try:
            # NamedTemporaryFile creates mode 0600 from the outset, even with a
            # permissive umask. Same-directory replacement stays atomic.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.token_path.parent,
                prefix=f".{self.token_path.name}.", delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                stream.write(creds_data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.token_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def authorize_interactive(self) -> bool:
        """For `commutecompass oauth` — opens browser OAuth flow.

        Returns whether flexible blocks may be created. Raises AuthError, keeping
        any saved token, if the new one could not read calendars.
        """
        # client_secret_json is the raw JSON string content, not a file path
        client_config = json.loads(self.client_secret_json)

        flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
        with _partial_consent():
            creds = flow.run_local_server(port=0)

        granted = _granted_scopes(creds)
        if READ_SCOPE not in granted or not creds.refresh_token:
            raise AuthError(
                "Google did not grant lasting permission to read calendars, so nothing was "
                "saved. Run `commutecompass oauth` again and allow viewing your calendars."
            )
        self._save_credentials(creds, scopes=granted)
        self._creds = creds
        return BLOCKS_SCOPE in granted

    def _build_service(self) -> googleapiclient.discovery.Resource:
        """Build the Google Calendar API service object."""
        from googleapiclient import discovery

        creds = self._load_credentials()
        return discovery.build("calendar", "v3", credentials=creds)

    @staticmethod
    def _parse_event_datetime(dt_str: str, tz_name: str | None = None) -> datetime:
        """Parse Google Calendar datetime and normalize to NYC timezone.

        Google may provide a timezone-aware ISO string (with Z/offset), or a
        naive datetime paired with a separate ``timeZone`` field.
        """
        parsed = datetime.fromisoformat(dt_str)
        if parsed.tzinfo is None:
            if tz_name:
                parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
            else:
                # Defensive fallback for malformed payloads with no tz info.
                parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
        return to_nyc(parsed)

    def fetch_events(
        self,
        calendars: list[CalendarSpec],
        start: datetime,
        end: datetime,
    ) -> list[Event]:
        """Fetch events from the specified calendars in the time window.

        Args:
            calendars: List of CalendarSpec objects to fetch from.
            start: Start of time window (aware datetime).
            end: End of time window (aware datetime).

        Returns:
            List of Event objects mapped from the Google Calendar API response.

        Raises:
            AuthError: If token refresh fails.
        """
        service = self._build_service()
        events: list[Event] = []

        for cal in calendars:
            if not cal.enabled:
                continue

            page_token: str | None = None
            seen_tokens: set[str] = set()
            while True:
                response = (
                    service.events()
                    .list(
                        calendarId=cal.id,
                        timeMin=start.isoformat(),
                        timeMax=end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        pageToken=page_token,
                    )
                    .execute()
                )

                # A broken page is a failed fetch, not an authoritative empty
                # calendar (nor permission to return earlier partial results).
                if not isinstance(response, Mapping):
                    raise CalendarFetchError("Invalid calendar response: expected a mapping")
                items = response.get("items") if self.require_complete else response.get("items", [])
                if not isinstance(items, list):
                    raise CalendarFetchError("Invalid calendar response: expected an items list")

                for index, item in enumerate(items):
                    try:
                        # Skip cancelled events and valid all-day events.
                        status = item.get("status", "confirmed")
                        if status == "cancelled":
                            continue
                        if self.require_complete and status not in ("confirmed", "tentative"):
                            raise ValueError("unknown calendar status")
                        event_id = item["id"]
                        if not isinstance(event_id, str) or not event_id.strip():
                            raise ValueError("missing event id")
                        start_info = item.get("start", {})
                        end_info = item.get("end", {})
                        if self.require_complete:
                            if not isinstance(start_info, Mapping) or not isinstance(end_info, Mapping):
                                raise ValueError("invalid calendar bounds")
                            if "date" in start_info or "date" in end_info:
                                if ("dateTime" in start_info or "dateTime" in end_info
                                        or date.fromisoformat(start_info["date"])
                                        >= date.fromisoformat(end_info["date"])):
                                    raise ValueError("invalid all-day bounds")
                                continue  # Valid all-day records are intentionally not planned.
                            if any(datetime.fromisoformat(info["dateTime"]).utcoffset() is None
                                   for info in (start_info, end_info)):
                                raise ValueError("timed event requires explicit offsets")
                        elif not start_info.get("dateTime") and start_info.get("date"):
                            continue

                        event = Event(
                            id=event_id,
                            calendar_id=cal.id,
                            calendar_name=cal.name,
                            title=item.get("summary", "(No title)"),
                            display_title_override=cal.display_title,
                            start=self._parse_event_datetime(
                                start_info["dateTime"], start_info.get("timeZone")
                            ),
                            end=self._parse_event_datetime(
                                end_info["dateTime"], end_info.get("timeZone")
                            ),
                            location_raw=item.get("location"),
                            location_resolved=None,
                            mode_override=None,
                            virtual=_is_virtual_only(item),
                            recurring_event_id=_recurring_id(item),
                        )
                        if (self.require_complete
                                and event.start.astimezone(UTC) >= event.end.astimezone(UTC)):
                            raise ValueError("nonpositive calendar event duration")
                    except (KeyError, ValueError, TypeError, AttributeError):
                        if self.require_complete:
                            raise CalendarFetchError(
                                f"Malformed calendar event at index={index}"
                            ) from None
                        # Never include payloads or exception text: they may contain
                        # private calendar titles, locations, or malformed values.
                        logging.getLogger(__name__).warning(
                            "Skipping malformed calendar event at index=%d", index
                        )
                        continue
                    events.append(event)

                page_token = response.get("nextPageToken")
                if self.require_complete and page_token is not None:
                    if not isinstance(page_token, str) or not page_token or page_token in seen_tokens:
                        raise CalendarFetchError("Invalid or repeated calendar page token")
                    seen_tokens.add(page_token)
                if not page_token:
                    break

        return events
