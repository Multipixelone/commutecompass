"""Strict validation of one request to set time aside, whoever sent it."""

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .projection import _ZONE_KEY
from .upstream import decode_json

MAX_BLOCK_BYTES = 4_096
MAX_TITLE_CHARS = 200
MAX_START_SKEW = timedelta(minutes=5)
MIN_LENGTH = timedelta(minutes=5)
MAX_LENGTH = timedelta(hours=4)

_KEYS = {"request_id", "title", "start_at", "end_at", "timezone"}
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
# Google stores whole seconds, so only a zero fraction can be honored.
_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.0+)?Z"
)
_NOT_ONE_LINE = {"Cc", "Cs", "Zl", "Zp"}


@dataclass(frozen=True, slots=True, repr=False)
class BlockRequest:
    """No repr, to keep the title out of tracebacks."""

    request_id: str
    title: str
    start: datetime
    end: datetime
    timezone: str


def wire_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_timezone(value: object) -> bool:
    if (
        not isinstance(value, str) or len(value) > 64 or not _ZONE_KEY.fullmatch(value)
        or value in ("localtime", "posixrules") or value.startswith(("posix/", "right/"))
    ):
        return False
    try:
        ZoneInfo(value)
    except (KeyError, OSError, ValueError):
        return False
    return True


def _instant(value: object) -> datetime:
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid block time")
    return datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)


def parse_block_request(raw: bytes, now: datetime) -> BlockRequest:
    """Raise ValueError unless every field is valid at ``now``."""
    if len(raw) > MAX_BLOCK_BYTES:
        raise ValueError("block request too large")
    try:
        # Decode first: json would otherwise also accept UTF-16 and UTF-32.
        document = decode_json(raw.decode("utf-8"))
    except RecursionError:
        raise ValueError("invalid block request") from None
    if not isinstance(document, dict) or set(document) != _KEYS:
        raise ValueError("invalid block request shape")
    request_id, title, timezone = (document[key] for key in ("request_id", "title", "timezone"))
    if (
        not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id)
        or not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_CHARS
        or any(unicodedata.category(char) in _NOT_ONE_LINE for char in title)
        or not is_timezone(timezone)
    ):
        raise ValueError("invalid block request")
    start, end = _instant(document["start_at"]), _instant(document["end_at"])
    if abs(start - now) > MAX_START_SKEW or not MIN_LENGTH <= end - start <= MAX_LENGTH:
        raise ValueError("invalid block times")
    return BlockRequest(request_id, title, start, end, timezone)


def block_reply(request: BlockRequest, occurrence_id: str) -> bytes:
    """The success body. ``label`` is the whole title, unlike the shortened feed label."""
    return json.dumps({
        "version": 1, "id": occurrence_id, "label": request.title,
        "start_at": wire_time(request.start), "end_at": wire_time(request.end),
        "timezone": request.timezone,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
