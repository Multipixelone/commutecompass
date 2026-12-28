"""Venue registry for known locations."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ValidationError

from commutecompass.models import ResolvedLocation
from commutecompass.places import PlaceNote, read_places

log = logging.getLogger(__name__)


def _normalize(s: str) -> str:
    """Normalize a string for comparison: lowercase, strip punctuation, collapse whitespace."""
    # Lowercase
    s = s.lower()
    # Strip punctuation (keep alphanumeric and spaces)
    s = re.sub(r"[^\w\s]", "", s)
    # Collapse whitespace
    s = re.sub(r"\s+", " ", s)
    return s.strip()


# rapidfuzz ratios run 0-100; require a strong overlap before claiming a match.
_FUZZY_THRESHOLD = 85.0


def _digit_runs(s: str) -> list[str]:
    """Extract digit sequences (e.g. room/studio numbers) in order, with repeats.

    Numbers carry meaning that edit-distance smears over: 'studio 100' and
    'studio 200' are 90% similar as strings but are different rooms.  Requiring
    digit runs to match exactly before a fuzzy comparison keeps those apart.
    Order and repeats count: '100 Example St Room 200' is not '200 Example St
    Room 100'.  A missed match falls through to the geocoder, which is safer
    than a wrong destination.
    """
    return re.findall(r"\d+", s)


class VenueEntry(BaseModel):
    """A known venue with aliases and resolution."""
    aliases: list[str]
    resolves_to: ResolvedLocation


def _index_places(places: Sequence[PlaceNote]) -> dict[str, PlaceNote | None]:
    """Map normalized names to notes; None marks a name that notes contest.

    A filename outranks another note's alias, as it does in the vault. Unlike
    the YAML file, a clash between hand-edited notes must not stop planning.
    """
    index: dict[str, PlaceNote | None] = {}
    contested: set[str] = set()
    names = [(_normalize(note.name), note) for note in places]
    aliases = [(_normalize(alias), note) for note in places for alias in note.aliases]
    for pairs in (names, aliases):
        claims: dict[str, PlaceNote | None] = {}
        for key, note in pairs:
            if not key or index.get(key) is note:
                continue
            if key in index or claims.get(key, note) is not note:
                contested.add(key)
            claims[key] = note if claims.get(key, note) is note else None
        index = {**claims, **index}
    if contested:
        log.warning("Place notes: %d name(s) claimed by more than one note", len(contested))
    return index


class VenueRegistry:
    """Known venues from YAML, optionally preceded by the user's place notes."""

    def __init__(self, entries: list[VenueEntry], places: Sequence[PlaceNote] = ()) -> None:
        self.entries = entries
        self._places = _index_places(places)
        # Build normalized alias -> entry index mapping for fast exact lookup
        self._exact: dict[str, int] = {}
        # Build list of (collapsed_alias, entry_index) for fuzzy matching.
        # Collapsed means whitespace removed so "Studio  100" and "Studio100" both → "studio100".
        self._fuzzy: list[tuple[str, int]] = []
        for idx, entry in enumerate(entries):
            for alias in entry.aliases:
                norm = _normalize(alias)
                previous = self._exact.get(norm)
                if previous is not None and previous != idx:
                    # Jobs log this, so it must not repeat an alias or address.
                    raise ValueError(
                        f"Duplicate venue alias shared by entries {previous + 1} and {idx + 1}"
                    )
                self._exact[norm] = idx
            for alias in entry.aliases:
                collapsed = re.sub(r"\s+", "", _normalize(alias))
                if collapsed:
                    self._fuzzy.append((collapsed, idx))

    @classmethod
    def load(cls, path: Path, places_dir: str | None = None) -> VenueRegistry:
        """Load venue entries from a YAML file, and place notes if configured.

        Errors name an entry or line number only: the parsers' own messages can
        quote the file, and callers log whatever is raised here.
        """
        try:
            with open(path, encoding="utf-8") as fh:
                raw = yaml.safe_load(fh)
        except (
            yaml.YAMLError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError,
            RecursionError,
        ) as exc:  # PyYAML leaks most of these for a value that does not fit its tag
            mark = getattr(exc, "problem_mark", None)
            where = f" near line {mark.line + 1}" if mark is not None else ""
            raise ValueError(f"Invalid YAML in the venues file{where}") from None
        if not isinstance(raw, list):
            raise TypeError("The venues file must be a list of entries")
        entries = []
        for number, item in enumerate(raw, start=1):
            try:
                # Inject source since YAML doesn't include it (always known_venues)
                item["resolves_to"]["source"] = "known_venues"
                # Timing belongs only to a winning Markdown note.
                item["resolves_to"].pop("timing", None)
                entries.append(VenueEntry.model_validate(item))
            except (ValidationError, LookupError, TypeError):
                raise ValueError(f"Invalid venue entry {number} in the venues file") from None
        return cls(entries=entries, places=read_places(Path(places_dir)) if places_dir else ())

    def match(self, raw: str) -> ResolvedLocation | None:
        """Match a raw location string against place notes and known aliases.

        Matching strategy (place notes precede venues within each step):
        1. Normalize input
        2. Exact alias match (normalized) → return resolution
        3. Fuzzy match: edit-distance ratio >= threshold on the whitespace-
           collapsed strings (so "Studio 100" and "Studio100" match), but only
           when both sides have the *same* digit runs in the same order — so different room
           numbers ("Studio 100" vs "Studio 200") never collide.
        4. Otherwise None
        """
        found = self._lookup(raw)
        return found[0] if found is not None else None

    def match_place(self, raw: str) -> ResolvedLocation | None:
        """The :meth:`match` result, but only when a place note supplied it."""
        found = self._lookup(raw)
        return found[0] if found is not None and found[1] else None

    def _lookup(self, raw: str) -> tuple[ResolvedLocation, bool] | None:
        """The winning destination and whether it came from a place note."""
        if not raw:
            return None

        from rapidfuzz import fuzz

        place_norm = _normalize(unicodedata.normalize("NFC", raw))
        place = self._places.get(place_norm)
        if place is not None:
            return place.resolves_to, True

        norm = _normalize(raw)

        # Step 1: exact match
        if norm in self._exact:
            idx = self._exact[norm]
            return self.entries[idx].resolves_to, False

        place = self._fuzzy_place(place_norm)
        if place is not None:
            return place.resolves_to, True

        # Step 2: fuzzy — edit-distance over whitespace-collapsed strings, gated
        # on matching digit runs.  Unlike the previous character-set Jaccard this
        # respects order (anagrams no longer match) and room numbers.
        collapsed_input = re.sub(r"\s+", "", norm)
        input_digits = _digit_runs(collapsed_input)
        for stored_collapsed, idx in self._fuzzy:
            if _digit_runs(stored_collapsed) != input_digits:
                continue
            if fuzz.ratio(collapsed_input, stored_collapsed) >= _FUZZY_THRESHOLD:
                return self.entries[idx].resolves_to, False

        return None

    def _fuzzy_place(self, norm: str) -> PlaceNote | None:
        """The closest note name, or None if it is contested or tied between notes."""
        from rapidfuzz import fuzz

        collapsed = norm.replace(" ", "")
        digits = _digit_runs(collapsed)
        best = _FUZZY_THRESHOLD
        closest: list[PlaceNote | None] = []
        for name, note in self._places.items():
            candidate = name.replace(" ", "")
            if _digit_runs(candidate) != digits:
                continue
            score = fuzz.ratio(collapsed, candidate)
            if score > best or (score == best and not closest):
                best, closest = score, [note]
            elif score == best:
                closest.append(note)
        first = closest[0] if closest else None
        return first if all(note is first for note in closest) else None
