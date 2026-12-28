"""Read-only destinations from a folder of hand-written Markdown place notes.

One note per place, directly inside the folder; the filename is the name. The
notes belong to their author: nothing here writes, and no mistake in one may
break planning, so an unusable note is skipped. Problems are logged as counts
only, because even a filename can be an address.
"""

from __future__ import annotations

import logging
import math
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Hashable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from commutecompass.models import PlaceTiming, ResolvedLocation

log = logging.getLogger(__name__)

MAX_NOTES = 5_000
MAX_NOTE_BYTES = 1_048_576
MAX_FRONTMATTER_CHARS = 65_536
MAX_ALIASES = 100
MAX_TEXT_CHARS = 500

_OPENING = re.compile(r"\ufeff?---[ \t]*\r?\n")
_CLOSING = re.compile(r"^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE)


@dataclass(frozen=True)
class PlaceNote:
    name: str
    aliases: tuple[str, ...]
    resolves_to: ResolvedLocation


class _Malformed(ValueError):
    pass


class _StrictLoader(yaml.SafeLoader):  # type: ignore[misc]
    """Safe loader that also rejects duplicate keys, anchors and aliases."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent) or getattr(self.peek_event(), "anchor", None):
            raise _Malformed
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        if not all(isinstance(key, Hashable) for key in keys) or len(set(keys)) != len(keys):
            raise _Malformed
        return super().construct_mapping(node, deep=deep)


def _properties(text: str) -> dict[str, object]:
    opening = _OPENING.match(text)
    if opening is None:
        return {}
    closing = _CLOSING.search(text, opening.end())
    if closing is None or closing.start() - opening.end() > MAX_FRONTMATTER_CHARS:
        raise _Malformed
    try:
        loaded = yaml.load(text[opening.end():closing.start()], Loader=_StrictLoader)
    except (
        yaml.YAMLError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError,
        RecursionError,
    ):
        raise _Malformed from None
    if loaded is None:
        return {}
    if not isinstance(loaded, dict) or not all(isinstance(key, str) for key in loaded):
        raise _Malformed
    return {key.casefold(): value for key, value in loaded.items()}


def _timing(props: dict[str, object], problems: Counter[str]) -> PlaceTiming:
    def minutes(key: str) -> int | None:
        value = props.get(key)
        if type(value) is int and 0 <= value <= 240:
            return value
        if key in props:
            problems[f"unusable {key}"] += 1
        return None

    return PlaceTiming(
        entry_minutes=minutes("entry_minutes") or 0,
        arrival_buffer_minutes=minutes("arrival_buffer_minutes") or 0,
        prep_minutes=minutes("prep_minutes"),
    )


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    clean = " ".join(value.split())
    return clean if clean.isprintable() and 0 < len(clean) <= MAX_TEXT_CHARS else None


def _coordinates(value: object) -> tuple[float, float] | None:
    parts = value.split(",") if isinstance(value, str) else value
    if not isinstance(parts, list) or len(parts) != 2:
        return None
    point: list[float] = []
    for part, limit in zip(parts, (90, 180), strict=True):
        if isinstance(part, bool) or not isinstance(part, (int, float, str)):
            return None
        try:
            number = float(part)
        except (ValueError, OverflowError):
            return None
        if not math.isfinite(number) or abs(number) > limit:
            return None
        point.append(number)
    return point[0], point[1]


def _destination(
    station: str | None, address: str | None, point: tuple[float, float] | None,
) -> ResolvedLocation | None:
    """Choose the one destination text that routing sends to Directions.

    ``station`` is a deliberate transit endpoint, so it wins over the postal
    ``address``. Bare coordinates are only the text when there is neither, but
    always accompany it for the offline estimate and arrival detection.
    """
    text = station or address or (f"{point[0]:.6f},{point[1]:.6f}" if point else None)
    if text is None:
        return None
    return ResolvedLocation(
        kind="station" if station else "address", value=text,
        lat=point[0] if point else None, lon=point[1] if point else None,
        # Not a new value: an older version must still be able to read saved plans.
        source="known_venues",
    )


def _read(name: str, directory: int) -> str:
    # O_NONBLOCK keeps a FIFO from hanging the open; it is then rejected.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_NOTE_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_NOTE_BYTES:
        raise OSError("note exceeds size limit")
    return raw.decode("utf-8")


def read_places(folder: Path) -> list[PlaceNote]:
    """Every usable note in name order; empty if the folder is unavailable."""
    notes: list[PlaceNote] = []
    problems: Counter[str] = Counter()
    try:
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except (OSError, ValueError) as exc:
        log.warning("Place notes unavailable (%s); using known venues only", type(exc).__name__)
        return notes
    try:
        names = sorted(
            name for name in os.listdir(directory)
            if name.endswith(".md") and not name.startswith(".")
        )
        if len(names) > MAX_NOTES:
            problems["over the note limit"] = len(names) - MAX_NOTES
        for filename in names[:MAX_NOTES]:
            try:
                props = _properties(_read(filename, directory))
            except UnicodeDecodeError:
                problems["not UTF-8"] += 1
                continue
            except OSError:
                problems["unreadable"] += 1
                continue
            except _Malformed:
                problems["malformed"] += 1
                continue
            station, address = _text(props.get("station")), _text(props.get("address"))
            point = _coordinates(props.get("coordinates"))
            for key, usable in (("station", station), ("address", address), ("coordinates", point)):
                if props.get(key) not in (None, "") and usable is None:
                    problems[f"unusable {key}"] += 1
            destination = _destination(station, address, point)
            if destination is None:
                continue  # A zone or neighborhood page is not somewhere to route to.
            raw_aliases = props.get("aliases")
            aliases = raw_aliases if isinstance(raw_aliases, list) else [raw_aliases]
            notes.append(PlaceNote(
                name=unicodedata.normalize("NFC", filename.removesuffix(".md")),
                aliases=tuple(
                    unicodedata.normalize("NFC", alias) for alias in aliases[:MAX_ALIASES]
                    if isinstance(alias, str) and len(alias) <= MAX_TEXT_CHARS
                ),
                resolves_to=destination.model_copy(update={"timing": _timing(props, problems)}),
            ))
    except OSError as exc:
        # A partial listing could hide a name clash; do not guess from it.
        log.warning("Place notes unavailable (%s); using known venues only", type(exc).__name__)
        return []
    finally:
        os.close(directory)
    if problems:
        log.warning("Place notes with problems: %s", ", ".join(
            f"{count} {reason}" for reason, count in sorted(problems.items())
        ))
    return notes
