"""Private travel state for one physical commute database."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from commutecompass.joblock import planning_lock

if TYPE_CHECKING:
    from commutecompass.config import Config

_VERSION = 1
_MAX_STATE_BYTES = 4096
# Match Today's zone-key grammar, but require an area-qualified name (or UTC)
# so abbreviations such as PST and platform-specific localtime are not accepted.
_ZONE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]*(?:/[A-Za-z_][A-Za-z0-9_.+-]*)+")
_GENERATION = re.compile(r"[0-9a-f]{32}")


class TravelError(RuntimeError):
    """Travel state could not safely be read or written."""


class InvalidTravelZone(TravelError):
    """The supplied zone is not an accepted IANA zone key."""


@dataclass(frozen=True, slots=True)
class TravelState:
    zone: str | None = None
    generation: str = ""
    rearm_pending: bool = False
    changed_at: datetime | None = None


def _validate_zone(zone: str) -> None:
    if zone != "UTC" and (
        len(zone) > 255 or not _ZONE_KEY.fullmatch(zone) or zone.startswith(("posix/", "right/"))
    ):
        raise InvalidTravelZone("use an IANA time zone such as Europe/London or UTC")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise InvalidTravelZone("use an IANA time zone such as Europe/London or UTC") from exc
    except OSError as exc:
        raise TravelError("could not read the IANA time zone database") from exc


def _resolved_db(config: Config) -> Path:
    try:
        db = Path(config.paths.db_path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise TravelError("could not resolve the travel state database path") from exc
    if not db.name:
        raise TravelError("invalid travel state database path")
    return db


def _state_path(db: Path) -> Path:
    return db.with_name(f".{db.name}.travel.json")


def read_travel(config: Config) -> TravelState:
    """Read an atomic snapshot without locking, creating files, or opening SQLite."""
    return _read_state(_state_path(_resolved_db(config)))


def _read_private(path: Path) -> bytes | None:
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_STATE_BYTES:
                raise TravelError("travel state is not a small regular file")
            raw = os.read(fd, _MAX_STATE_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        raise TravelError("could not read travel state") from exc
    if len(raw) > _MAX_STATE_BYTES:
        raise TravelError("travel state is too large")
    return raw


def _read_state(path: Path) -> TravelState:
    raw = _read_private(path)
    if raw is None:
        return TravelState()
    try:
        data = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "zone", "generation", "rearm_pending", "changed_at"}
            or type(data["version"]) is not int
            or data["version"] != _VERSION
        ):
            raise ValueError("unexpected travel state schema")
        zone, generation, pending, raw_time = (
            data["zone"], data["generation"], data["rearm_pending"], data["changed_at"],
        )
        if (
            (zone is not None and not isinstance(zone, str))
            or not isinstance(generation, str) or not _GENERATION.fullmatch(generation)
            or not isinstance(pending, bool) or (zone is not None and pending)
            or not isinstance(raw_time, str)
        ):
            raise ValueError("invalid travel state fields")
        if zone is not None:
            _validate_zone(zone)
        changed_at = datetime.fromisoformat(raw_time)
        if changed_at.utcoffset() != UTC.utcoffset(None):
            raise ValueError("transition time must be UTC")
        return TravelState(zone, generation, pending, changed_at.astimezone(UTC))
    except (ValueError, InvalidTravelZone, RecursionError) as exc:
        raise TravelError("invalid or unsupported travel state") from exc


@contextmanager
def _state_lock(path: Path) -> Iterator[None]:
    """Serialize writers, including rearm from a caller with a planning lease."""
    try:
        fd = os.open(
            path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise TravelError("travel state lock is not a regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
    except OSError as exc:
        raise TravelError("could not lock or update travel state") from exc


def _write_state(path: Path, state: TravelState) -> None:
    assert state.changed_at is not None
    data = {
        "version": _VERSION,
        "zone": state.zone,
        "generation": state.generation,
        "rearm_pending": state.rearm_pending,
        "changed_at": state.changed_at.isoformat(),
    }
    _write_private(path, data)


def _write_private(path: Path, data: object) -> None:
    temporary: Path | None = None
    try:
        # NamedTemporaryFile creates the replacement with mode 0600.
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _consume_overdue_pings(db: Path, now: datetime) -> None:
    from commutecompass.store import Store

    try:
        db.stat()
    except FileNotFoundError:
        return
    store = Store(db)
    store.init_schema()
    for ping in store.pending_pings(before=now):
        store.claim_ping_entry(ping.id, now, due_only=True)


def _transition(config: Config, zone: str | None) -> TravelState:
    db = _resolved_db(config)
    path = _state_path(db)
    try:
        with planning_lock(db, shared=False), _state_lock(path):
            current = _read_state(path)
            if current.zone == zone:
                return current
            now = datetime.now(UTC)
            if zone is None:
                # Poll cannot race this sweep, and a failure leaves travel mode on.
                _consume_overdue_pings(db, now)
            new = TravelState(zone, uuid4().hex, zone is None, now)
            _write_state(path, new)
            return new
    except OSError as exc:
        raise TravelError("could not update travel state") from exc


def set_travel(config: Config, zone: str) -> TravelState:
    """Switch to an explicit IANA time zone; repeat of that zone is a no-op."""
    _validate_zone(zone)
    return _transition(config, zone)


def clear_travel(config: Config) -> TravelState:
    """Return home and leave the ringer disarmed until a fresh wake is published."""
    return _transition(config, None)


def mark_rearmed(config: Config, generation: str) -> None:
    """Compare and clear a pending rearm without acquiring the planning lock."""
    if not generation:
        return
    path = _state_path(_resolved_db(config))
    with _state_lock(path):
        current = _read_state(path)
        if current.generation == generation and current.zone is None and current.rearm_pending:
            _write_state(path, replace(current, rearm_pending=False))
