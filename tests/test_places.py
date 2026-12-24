"""Place notes: destination choice, name matching, fault isolation and cache independence."""

from __future__ import annotations

import logging
import os
import signal
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from commutecompass.models import ResolvedLocation, ZoneInfo
from commutecompass.resolver import resolve
from commutecompass.store import Store
from commutecompass.venues import VenueRegistry


@pytest.fixture
def places(tmp_path: Path) -> Path:
    folder = tmp_path / "Places"
    folder.mkdir()
    return folder


@pytest.fixture
def store(tmp_db_path: Path) -> Store:
    result = Store(tmp_db_path)
    result.init_schema()
    return result


def _note(folder: Path, name: str, properties: str) -> Path:
    path = folder / f"{name}.md"
    path.write_text(f"---\n{properties}\n---\nSynthetic prose.\n", encoding="utf-8")
    return path


def _registry(folder: Path, venues: str = "[]") -> VenueRegistry:
    path = folder.parent / "venues.yaml"
    path.write_text(venues, encoding="utf-8")
    return VenueRegistry.load(path, str(folder))


def _value(registry: VenueRegistry, raw: str) -> str | None:
    found = registry.match(raw)
    return found.value if found is not None else None


# Catches: the wrong text being sent to routing, coordinates being dropped when
# there is a better text, or latitude and longitude being swapped.
@pytest.mark.parametrize(("properties", "expected"), [
    ('station: Example Terminal\naddress: 200 Example St\ncoordinates: "40.5, -73.25"',
     ("station", "Example Terminal", 40.5, -73.25)),
    ("address: 200 Example St\ncoordinates: [40.5, -73.25]",
     ("address", "200 Example St", 40.5, -73.25)),
    ("station: ''\naddress: 200 Example St", ("address", "200 Example St", None, None)),
    ('coordinates: "40.5, -73.25"', ("address", "40.500000,-73.250000", 40.5, -73.25)),
    ("coordinates: [-73.25, 140.5, 0]", None),
    ("coordinates: [140.5, -73.25]", None),
    ("zone: Example Zone\nradius: 100", None),
])
def test_destination_is_station_then_address_then_coordinates(
    places: Path, properties: str, expected: tuple[str, str, float | None, float | None] | None,
) -> None:
    _note(places, "Example Hall", properties)
    found = _registry(places).match_place("Example Hall")
    actual = (found.kind, found.value, found.lat, found.lon) if found is not None else None
    assert actual == expected


# Catches: any two adjacent precedence levels being swapped. Each step removes
# the current winner, so the next level must take over for the same raw text.
def test_resolution_precedence(places: Path, store: Store) -> None:
    raw = "Example Concert Hall"
    exact = _note(places, raw, "address: exact note")
    fuzzy = _note(places, "Example Concert Halls", "address: fuzzy note")
    exact_venue = "- aliases: [Example Concert Hall]\n  resolves_to: {kind: address, value: exact venue}\n"
    fuzzy_venue = "- aliases: [Example Concert Hal]\n  resolves_to: {kind: address, value: fuzzy venue}\n"
    zone = ZoneInfo(name="zone", lat=1.0, lon=2.0)

    def winner(venues: str, zones: dict[str, ZoneInfo] | None = None) -> str | None:
        # A fresh key per step: venue results are cached by design.
        with store._connect() as conn:
            conn.execute("DELETE FROM geocode_cache")
        found = resolve(raw, venues=_registry(places, venues), store=store, ha_zones=zones,
                        geocoder=lambda _: None, llm=MagicMock())
        return found.value if found is not None else None

    both = exact_venue + fuzzy_venue
    assert winner(both, {raw.lower(): zone}) == "zone"
    assert winner(both) == "exact note"
    exact.unlink()
    assert winner(both) == "exact venue"
    assert winner(fuzzy_venue) == "fuzzy note"
    fuzzy.unlink()
    assert winner(fuzzy_venue) == "fuzzy venue"


# Catches: a contested name resolving to whichever file sorts first or last.
def test_contested_names_are_dropped_but_filename_beats_alias(places: Path) -> None:
    _note(places, "Amber Gallery", "address: amber\naliases: [Cobalt Theater, Shared Loft]")
    _note(places, "Cobalt Theater", "address: cobalt\naliases: [Shared Loft, Cobalt Theater]")
    _note(places, "Violet Room", "address: violet one")
    _note(places, "violet room!", "address: violet two\naliases: [Upstairs Parlor]")
    registry = _registry(places)
    assert _value(registry, "Cobalt Theater") == "cobalt"
    assert _value(registry, "Amber Gallery") == "amber"
    assert _value(registry, "Upstairs Parlor") == "violet two"  # Only the shared name is lost.
    for contested in ("Shared Loft", "Shared Loftt", "Violet Room", "Violet Rooms"):
        assert registry.match(contested) is None, contested


# Catches: guessing between equally close notes, or treating two names of one
# note as a tie with itself.
def test_fuzzy_ties_between_notes_are_not_guessed(places: Path) -> None:
    _note(places, "Example Studio A", "address: a")
    other = _note(places, "Example Studio B", "address: b")
    assert _registry(places).match("Example Studio C") is None
    other.unlink()
    _note(places, "Example Studio A", "address: a\naliases: [Example Studio B]")
    assert _value(_registry(places), "Example Studio C") == "a"


# Catches: a different room, floor or building being treated as a typo.
@pytest.mark.parametrize(("name", "raw"), [
    ("Example Studio 100", "Example Studio 200"),
    ("Example Studio 100", "Example Studio"),
    ("100 Example Street Room 200", "200 Example Street Room 100"),
])
def test_differing_digits_never_fuzzy_match(places: Path, name: str, raw: str) -> None:
    _note(places, name, "address: a")
    registry = _registry(places)
    assert _value(registry, name) == "a"
    assert registry.match(raw) is None


@pytest.fixture
def no_hang() -> Iterator[None]:
    """Turn a blocked FIFO read into a failure instead of a stuck suite."""
    def expired(*_args: object) -> None:
        raise AssertionError("reading place notes blocked")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(10)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _raw(content: bytes) -> Callable[[Path], object]:
    return lambda path: path.write_bytes(content)


def _symlink(path: Path) -> None:
    target = path.parent.parent / "outside.md"
    target.write_text("---\naddress: 1 Sentinel St\n---\n", encoding="utf-8")
    path.symlink_to(target)


# Catches: one hand-edited or hostile file stopping planning, hanging it, or
# putting its name or contents in the journal.
@pytest.mark.parametrize("make", [
    pytest.param(_raw(b"---\naddress: [1 Sentinel St\n---\n"), id="bad-yaml"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\n"), id="unclosed"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\nx: !!bool maybe\n---\n"), id="bad-bool"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\nx: !!int ''\n---\n"), id="bad-int"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\nx: !!timestamp no\n---\n"), id="bad-time"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\nx: " + b"[" * 5_000 + b"\n---\n"), id="nested"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\naddress: 2 Sentinel St\n---\n"), id="twice"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St \xff\n---\n"), id="not-utf8"),
    pytest.param(_raw(b"---\naddress: 1 Sentinel St\n---\n" + b"x" * 1_048_576), id="oversized"),
    pytest.param(_symlink, id="symlink"),
    pytest.param(os.mkfifo, id="fifo"),
    pytest.param(os.mkdir, id="directory"),
])
def test_unusable_note_is_skipped_without_affecting_others_or_leaking(
    places: Path, no_hang: None, caplog: pytest.LogCaptureFixture, make: Callable[[Path], object],
) -> None:
    make(places / "Sentinel Hall.md")
    # On both sides in name order, so stopping early is also caught.
    _note(places, "Amber Gallery", "address: amber")
    _note(places, "Violet Room", "address: violet")
    with caplog.at_level(logging.DEBUG):
        registry = _registry(places)
    assert registry.match("Sentinel Hall") is None
    assert (_value(registry, "Amber Gallery"), _value(registry, "Violet Room")) == ("amber", "violet")
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "sentinel" not in caplog.text.casefold()


# Catches: values from usable, contested or partly unusable notes in any log level.
def test_matching_logs_no_note_content(
    places: Path, store: Store, caplog: pytest.LogCaptureFixture,
) -> None:
    _note(places, "Sentinel Hall",
          'address: 1 Sentinel St\ncoordinates: "91.125, 7.375"\naliases: [Sentinel Loft]')
    _note(places, "Sentinel Room", 'coordinates: "41.125, -71.375"\naliases: [Sentinel Loft]')
    with caplog.at_level(logging.DEBUG):
        registry = _registry(places)
        for raw in ("Sentinel Hall", "Sentinel Room"):
            assert resolve(raw, venues=registry, store=store, geocoder=lambda _: None,
                           llm=MagicMock()) is not None
    assert "1 name(s)" in caplog.text and "1 unusable coordinates" in caplog.text
    for private in ("sentinel", "91.125", "7.375", "41.125", "71.375"):
        assert private not in caplog.text.casefold()


def test_missing_folder_falls_back_to_venues(places: Path, caplog: pytest.LogCaptureFixture) -> None:
    places.rmdir()
    registry = _registry(
        places, "- aliases: [Example Hall]\n  resolves_to: {kind: address, value: venue}\n",
    )
    assert _value(registry, "Example Hall") == "venue"
    assert str(places) not in caplog.text


# Catches: the notes' tolerance of clashes being extended to the YAML file.
def test_duplicate_yaml_aliases_still_raise_with_notes_configured(places: Path) -> None:
    _note(places, "Example Hall", "address: note")
    entry = "- aliases: [Example Hall]\n  resolves_to: {kind: address, value: %s}\n"
    with pytest.raises(ValueError, match="Duplicate venue alias"):
        _registry(places, entry % "one" + entry % "two")


# Catches: an old cache row shadowing a note, or a note's destination being
# cached and then outliving an edit or the note itself.
def test_notes_bypass_the_geocode_cache(places: Path, store: Store) -> None:
    stale = ResolvedLocation(kind="address", value="stale", source="geocode")
    store.cache_geocode("example hall", stale)

    def rows() -> list[tuple[Any, ...]]:
        with store._connect() as conn:
            return conn.execute("SELECT * FROM geocode_cache ORDER BY raw").fetchall()

    def destination(raw: str) -> str | None:
        llm = MagicMock()
        llm.resolve_location.return_value = None
        found = resolve(raw, venues=_registry(places), store=store, geocoder=lambda _: None, llm=llm)
        return found.value if found is not None else None

    before = rows()
    hall = _note(places, "Example Hall", "address: first")
    loft = _note(places, "Uncached Loft", "address: loft")
    assert (destination("Example Hall"), destination("Uncached Loft")) == ("first", "loft")
    _note(places, "Example Hall", "address: second")
    assert destination("Example Hall") == "second"
    assert rows() == before
    hall.unlink()
    loft.unlink()
    assert destination("Example Hall") == "stale"  # The row was ignored, not deleted.
    assert destination("Uncached Loft") is None
