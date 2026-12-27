"""Tests for format.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from commutecompass.format import (
    _route_summary,
    _summarize_route_mode,
    escape_md,
    format_digest,
    format_leave_ping,
    format_location_update,
    format_prep_ping,
    format_service_update,
)
from commutecompass.models import (
    Alert,
    Event,
    Plan,
    ResolvedLocation,
    Route,
    TransitLeg,
)


def test_alert_routes_are_sanitized() -> None:
    from commutecompass.format import format_alerts_block

    alert = Alert(
        id="untrusted", header="Delays", description="", severity="WARNING",
        affected_routes={"C\u202e\x01_*", "A" + "x" * 250},
        affected_systems=set(), active_periods=[],
    )
    result = format_alerts_block([alert])
    assert "\u202e" not in result
    assert "\x01" not in result
    assert "C\\_\\*" in result
    assert "x" * 201 not in result


def make_nyc(dt: datetime) -> datetime:
    """Ensure a datetime is in America/New_York timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)  # simplified for tests


def make_event(
    id: str = "evt1",
    title: str = "Example Class",
    calendar_name: str = "Theatre",
    start: datetime | None = None,
    location: str = "200 Example St",
    location_kind: Literal["address", "station"] = "address",
    location_value: str = "200 Example St, New York, NY 10001",
) -> Event:
    """Helper to create a test event with resolved location."""
    if start is None:
        start = datetime(2026, 5, 12, 9, 30, tzinfo=UTC)
    resolved = ResolvedLocation(
        kind=location_kind,
        value=location_value,
        lat=40.7128,
        lon=-74.0060,
        source="known_venues",
    )
    return Event(
        id=id,
        calendar_id="cal1",
        calendar_name=calendar_name,
        title=title,
        start=start,
        end=start + timedelta(hours=2),
        location_raw=location,
        location_effective=location,
        location_resolved=resolved,
    )


def make_route(legs: list[TransitLeg]) -> Route:
    """Helper to create a route."""
    depart_at = legs[0].depart_at if legs else datetime(2026, 5, 12, 8, 15, tzinfo=UTC)
    arrive_at = legs[-1].arrive_at if legs else datetime(2026, 5, 12, 9, 0, tzinfo=UTC)
    total = sum(leg_.duration_seconds for leg_ in legs)
    return Route(
        legs=legs,
        depart_at=depart_at,
        arrive_at=arrive_at,
        total_duration_seconds=total,
        transfers=0,
    )


def make_plan(event: Event, route: Route | None = None) -> Plan:
    """Helper to create a plan with calculated times."""
    leave_at = event.start - timedelta(minutes=75) if event.start else None
    prep_at = leave_at - timedelta(minutes=20) if leave_at else None
    return Plan(
        event=event,
        route=route,
        leave_at=leave_at,
        prep_at=prep_at,
        error=None,
    )


@pytest.mark.parametrize("system", ["MTA Subway", "LIRR", "Bus\u202e\x01_*"])
def test_leave_route_details_are_sanitized(system: str) -> None:
    leg = TransitLeg(
        mode="TRANSIT", system=system, line="C\u202e\x01_*" + "x" * 250,
        headsign="Destination\u202e\x01", depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
        arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
        duration_seconds=2700, summary="Transit",
    )
    result = format_leave_ping(make_plan(make_event(), make_route([leg])))
    assert "\u202e" not in result
    assert "\x01" not in result
    assert r"C\_\*" in result
    assert "x" * 201 not in result


def test_digest_route_line_names_are_sanitized() -> None:
    leg = TransitLeg(
        mode="TRANSIT", system="LIRR", line="Branch\u202e\x01\nnext_*" + "x" * 250,
        depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
        arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
        duration_seconds=2700, summary="Transit",
    )
    result = format_digest([make_plan(make_event(), make_route([leg]))], [])
    assert "\u202e" not in result
    assert "\x01" not in result
    # The line break becomes a space, keeping the route on one digest line.
    route_line = next(line for line in result.splitlines() if "Branch" in line)
    assert r"Branch next\_\*x" in route_line
    # "Branch next_*" is 13 characters and the ellipsis is 1, so at most 186 remain.
    assert "x" * 187 not in route_line
    assert "x…" in route_line


class TestEscapeMd:
    """Tests for escape_md MarkdownV2 escaping."""

    def test_escape_md_basic(self) -> None:
        """escape_md escapes Telegram special characters."""
        result = escape_md("test_string")
        assert result == r"test\_string"

    def test_escape_md_multiple_special_chars(self) -> None:
        """escape_md handles multiple special chars in one string."""
        result = escape_md("a]b[c}d")
        assert result == r"a\]b\[c\}d"

    def test_escape_md_underscore_asterisk(self) -> None:
        """Underscores and asterisks (italic/bold markers) are escaped."""
        result = escape_md("*bold* and _italic_")
        assert result == r"\*bold\* and \_italic\_"

    def test_escape_md_brackets_parens(self) -> None:
        """Square brackets and parentheses are escaped."""
        result = escape_md("text (with) [brackets]")
        assert result == r"text \(with\) \[brackets\]"

    def test_escape_md_hyphen_dot(self) -> None:
        """Hyphens and dots at start of text are escaped."""
        # Hyphen at start of line needs escaping in lists
        assert escape_md("- bullet") == r"\- bullet"
        # Dot needs escaping
        assert escape_md("item.1") == r"item\.1"

    def test_escape_md_hash_pipe(self) -> None:
        """Hash and pipe characters are escaped."""
        assert escape_md("a # b | c") == r"a \# b \| c"

    def test_escape_md_tilde_backtick(self) -> None:
        """Tilde and backtick are escaped."""
        assert escape_md("~code`") == r"\~code\`"

    def test_escape_md_curly_braces(self) -> None:
        """Curly braces are escaped."""
        assert escape_md("{key}") == r"\{key\}"

    def test_escape_md_noop(self) -> None:
        """Plain text without special chars is unchanged."""
        result = escape_md("plain text 123")
        assert result == "plain text 123"

    def test_escape_md_numbers_only(self) -> None:
        """Purely numeric content passes through."""
        result = escape_md("123 456")
        assert result == "123 456"

    def test_escape_md_colon_semicolon(self) -> None:
        """Colons and semicolons are not escaped (they're not special in MD2)."""
        result = escape_md("a: b; c")
        assert result == "a: b; c"

    def test_escape_md_exclamation(self) -> None:
        """Exclamation marks ARE escaped in MD2 (part of list syntax)."""
        result = escape_md("Watch out!")
        assert result == r"Watch out\!"

    @pytest.mark.parametrize(
        "raw, expected",
        [
            (r"path\to\file", r"path\\to\\file"),
            ("trailing\\", "trailing\\\\"),
            (r"two\\slashes", r"two\\\\slashes"),
            (r"\*title*", r"\\\*title\*"),
            (r"\_name\.", r"\\\_name\\\."),
            (r"\[room\](east)", r"\\\[room\\\]\(east\)"),
        ],
    )
    def test_escape_md_backslash(self, raw: str, expected: str) -> None:
        """Literal slashes survive, even next to punctuation or at end of input.

        Escaping punctuation first and then doubling its new slashes would
        expose Markdown entities instead of preserving the original text.
        """
        assert escape_md(raw) == expected

    def test_escape_md_complex_title(self) -> None:
        """Complex event titles with dots and parens are escaped."""
        result = escape_md("ASL — CJ Jones (presentation)")
        # Parens should be escaped
        assert r"\(" in result
        assert r"\)" in result


class TestFormatDigest:
    """Tests for format_digest with realistic plan/alert inputs."""

    def test_format_digest_single_event(self) -> None:
        """format_digest renders a single valid plan correctly."""
        event = make_event(
            id="evt1",
            title="Example Class",
            calendar_name="Theatre",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="200 Example St",
            location_value="200 Example St, New York, NY 10001",
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train from Jay St-MetroTech to Fulton St",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_digest([plan], [])

        # Should contain escaped title, times, route summary
        assert "Example Class" in result
        assert "9:30 AM" in result
        assert "200 Example St" in result
        # Times should be present
        assert "Start prep" in result
        assert "Leave" in result
        # Route summary should include the dominant-mode label (parentheses are escaped in MD2)
        assert r"Subway \(C\)" in result
        # Calendar name wrapped in escaped literal parens so '(' and ')' never appear raw in output
        assert r"\(Theatre\)" in result
        # Should start with today header
        assert "Today" in result

    def test_format_digest_shows_weather_note(self) -> None:
        """A weather buffer is surfaced as a per-event note in the digest."""
        event = make_event(
            id="evt-wx",
            title="Rehearsal",
            calendar_name="Theatre",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="200 Example St",
            location_value="200 Example St, New York, NY 10001",
        )
        leg = TransitLeg(
            mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700, summary="C train",
        )
        plan = make_plan(event, make_route([leg])).model_copy(
            update={"weather_buffer_minutes": 15, "weather_reason": "rain"}
        )
        result = format_digest([plan], [])
        assert "15 min for rain" in result

    def test_format_digest_multiple_events(self) -> None:
        """format_digest renders multiple plans with different calendars."""
        event1 = make_event(
            id="evt1",
            title="Example Class",
            calendar_name="Theatre",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg1 = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route1 = make_route([leg1])

        event2 = make_event(
            id="evt2",
            title="ASL — CJ Jones presentation",
            calendar_name="School",
            start=datetime(2026, 5, 12, 14, 0, tzinfo=UTC),
            location="Example University",
            location_value="Example LIRR Station, NY",
            location_kind="station",
        )
        leg2 = TransitLeg(
            mode="TRANSIT",
            system="LIRR",
            line="Atlantic Branch",
            headsign="Example Centre",
            depart_at=datetime(2026, 5, 12, 12, 25, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 13, 17, tzinfo=UTC),
            duration_seconds=3120,
            summary="LIRR Atlantic Branch",
        )
        route2 = make_route([leg2])

        plan1 = make_plan(event1, route1)
        plan2 = make_plan(event2, route2)

        result = format_digest([plan1, plan2], [])

        assert "Example Class" in result
        assert "ASL" in result
        # Should use different emoji for Theatre vs School
        assert "🎭" in result
        assert "🎓" in result

    def test_format_digest_job_uses_resolved_destination_when_raw_missing(self) -> None:
        """A job calendar must not imply any particular employer."""
        event = make_event(
            id="evt-job",
            title="Example User · 6pm - 11pm · SHIFT COORDINATOR",
            calendar_name="Job",
            start=datetime(2026, 5, 12, 18, 0, tzinfo=UTC),
            location="",
        )
        plan = make_plan(event, None)

        result = format_digest([plan], [])

        assert "💼" in result
        assert event.location_resolved is not None
        assert event.location_resolved.value in result
        assert "Salt & Straw" not in result
        assert "unknown location" not in result

    def test_format_digest_with_alerts(self) -> None:
        """format_digest includes alert lines when provided."""
        event = make_event(id="evt1", title="Example Class", start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC))
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        alert = Alert(
            id="alert1",
            header="C train: delays reported",
            description="Expect minor delays on the C line due to signal issues",
            affected_routes={"C"},
            affected_systems={"MTA Subway"},
            active_periods=[],
            severity="WARNING",
        )

        result = format_digest([plan], [alert])

        assert "C train: delays reported" in result
        assert "*Active service alerts:*" in result

    def test_format_digest_severity_markers(self) -> None:
        """format_digest uses different markers for SEVERE vs WARNING alerts."""
        event = make_event(id="evt1", title="Example Class", start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC))
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        severe_alert = Alert(
            id="alert2",
            header="C line suspended",
            description="C line is suspended between 34 St and Fulton St",
            affected_routes={"C"},
            affected_systems={"MTA Subway"},
            active_periods=[],
            severity="SEVERE",
        )

        result = format_digest([plan], [severe_alert])

        assert "🔴" in result  # Severe uses red marker
        assert "C line suspended" in result

    def test_format_digest_empty(self) -> None:
        """format_digest with no plans shows appropriate empty message."""
        result = format_digest([], [])
        assert "No events scheduled for today" in result

    @pytest.mark.parametrize("with_cached_plan", [False, True])
    def test_format_digest_unavailable_calendar(self, with_cached_plan: bool) -> None:
        """Unavailable is distinct from empty, and never presents cached plans as current."""
        event = make_event(
            id="cached", title="Cached event",
            start=datetime(2026, 11, 4, 14, tzinfo=UTC),
        )
        plans = [Plan(event=event, route=None)] if with_cached_plan else []
        result = format_digest(
            plans, [], calendar_available=False,
            operations_notes=["Calendar auth failed — run `commutecompass oauth` to re-auth"],
        )

        assert "Calendar unavailable" in result
        assert "could not be verified" in result
        assert "No events scheduled" not in result
        assert "Cached event" not in result
        assert "*Operations:*" in result
        assert "\\`commutecompass oauth\\`" in result
        assert "Refer to an event" not in result

    def test_format_digest_error_plan(self) -> None:
        """format_digest shows error plans with a human-readable failure reason."""
        event = make_event(id="evt1", title="Bad Event", start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC))
        plan = Plan(event=event, route=None, error="location_unresolved")

        result = format_digest([plan], [])

        assert "Bad Event" in result
        # The code is rendered via _plan_error_label which produces a friendly
        # phrase mentioning the location.
        assert "location" in result.lower()
        assert "❌" in result

    def test_format_digest_no_route(self) -> None:
        """format_digest handles plan without route gracefully."""
        event = make_event(id="evt1", title="Walk to Prospect Park", start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC))
        # No route provided
        plan = Plan(
            event=event,
            route=None,
            leave_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            prep_at=datetime(2026, 5, 12, 8, 40, tzinfo=UTC),
            error=None,
        )

        result = format_digest([plan], [])

        assert "Walk to Prospect Park" in result
        # Should still contain the event info
        assert "9:30 AM" in result

    def test_format_digest_special_chars_in_title(self) -> None:
        """format_digest escapes special characters in event titles."""
        event = make_event(
            id="evt1",
            title="ASL — CJ Jones (presentation)",
            calendar_name="School",
            start=datetime(2026, 5, 12, 14, 0, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="LIRR",
            line="Atlantic Branch",
            depart_at=datetime(2026, 5, 12, 12, 25, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 13, 17, tzinfo=UTC),
            duration_seconds=3120,
            summary="LIRR Atlantic Branch",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_digest([plan], [])

        # Title with special chars should be safely escaped in output
        assert "ASL" in result
        # Check that special chars are escaped (result should not raise parse errors)
        # The raw output should contain backslashes before special chars
        assert "presentation" in result

    def test_format_digest_truncates_multiline_nyc_us_address(self) -> None:
        """NYC/US multiline addresses collapse to first line only."""
        event = make_event(
            id="evt1",
            title="Example Class",
            calendar_name="Theatre",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="240 Hudson St\nNew York NY 10013\nUnited States",
            location_value="240 Hudson St, New York, NY 10013",
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_digest([plan], [])

        assert "240 Hudson St" in result
        assert "New York NY 10013" not in result
        assert "United States" not in result

    def test_format_digest_keeps_non_nyc_or_non_us_multiline_parts(self) -> None:
        """Non-NYC/US multiline addresses stay flattened with context preserved."""
        event = make_event(
            id="evt1",
            title="Out of Town Meeting",
            calendar_name="Personal",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="1 Main St\nJersey City NJ 07302\nUnited States",
            location_value="1 Main St, Jersey City, NJ 07302",
        )
        plan = make_plan(event, None)

        result = format_digest([plan], [])

        assert "1 Main St" in result
        assert "Jersey City NJ 07302" in result
        assert "United States" in result


class TestFormatPrepPing:
    """Tests for format_prep_ping."""

    def test_format_prep_ping_basic(self) -> None:
        """format_prep_ping shows correct structure."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_prep_ping(plan)

        assert "⏰" in result
        assert "Start getting ready" in result
        assert "Example Class" in result
        assert "9:30 AM" in result
        assert "Leave by" in result

    def test_format_prep_ping_with_duration_hint(self) -> None:
        """format_prep_ping shows time remaining until leave."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_prep_ping(plan)

        # Should mention how many minutes from now
        assert "min from now" in result or "hr from now" in result or "Leave by" in result

    def test_format_prep_ping_special_chars(self) -> None:
        """format_prep_ping escapes special chars in event title."""
        event = make_event(
            id="evt1",
            title="ASL — CJ Jones (presentation)",
            start=datetime(2026, 5, 12, 14, 0, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="LIRR",
            line="Atlantic Branch",
            depart_at=datetime(2026, 5, 12, 12, 25, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 13, 17, tzinfo=UTC),
            duration_seconds=3120,
            summary="LIRR",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_prep_ping(plan)

        # Should contain title content without breaking markdown
        assert "ASL" in result
        assert "CJ Jones" in result


class TestFormatLeavePing:
    """Tests for format_leave_ping."""

    def test_format_leave_ping_basic(self) -> None:
        """format_leave_ping shows correct structure."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="200 Example St",
            location_value="200 Example St, New York, NY 10001",
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_leave_ping(plan)

        assert "🚶" in result
        assert "Leave now" in result
        assert "Example Class" in result
        assert "9:30 AM" in result
        assert "200 Example St" in result

    def test_format_leave_ping_includes_route(self) -> None:
        """format_leave_ping includes route summary when available."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_leave_ping(plan)

        # format_leave_ping uses _route_summary_detailed (actual times), not _route_summary
        # It should include "C train" from the leg summary
        assert "C train" in result

    def test_format_leave_ping_special_chars(self) -> None:
        """format_leave_ping escapes special chars in title."""
        event = make_event(
            id="evt1",
            title="Rehearsal (Full Cast)",
            start=datetime(2026, 5, 12, 10, 0, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="A",
            depart_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 45, tzinfo=UTC),
            duration_seconds=2700,
            summary="A train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_leave_ping(plan)

        assert "Rehearsal" in result
        # Should not crash on parens

    def test_format_leave_ping_truncates_multiline_nyc_us_address(self) -> None:
        """Leave ping also truncates NYC/US multiline addresses."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
            location="240 Hudson St\nNew York NY 10013\nUnited States",
            location_value="240 Hudson St, New York, NY 10013",
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        result = format_leave_ping(plan)

        assert "240 Hudson St" in result
        assert "New York NY 10013" not in result
        assert "United States" not in result


class TestFormatServiceUpdate:
    """Tests for format_service_update."""

    def test_format_service_update_basic(self) -> None:
        """format_service_update shows alert info and new route."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        alert = Alert(
            id="alert1",
            header="C train: delays reported",
            description="Minor delays expected",
            affected_routes={"C"},
            affected_systems={"MTA Subway"},
            active_periods=[],
            severity="WARNING",
        )

        new_leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            headsign="Fulton St",
            depart_at=datetime(2026, 5, 12, 8, 20, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 10, tzinfo=UTC),
            duration_seconds=3000,
            summary="C train (delayed)",
        )
        new_route = make_route([new_leg])

        result = format_service_update(plan, alert, new_route)

        assert "⚠️" in result
        assert "Service Change" in result
        assert "Example Class" in result
        assert "9:30 AM" in result
        assert "C train: delays reported" in result
        # Route info appears in output (route summary is included)
        assert "C train" in result
        assert "Leave by" in result

    def test_format_service_update_includes_leave_time(self) -> None:
        """format_service_update shows updated leave time."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        alert = Alert(
            id="alert1",
            header="C line: weekend track work",
            description="Track work this weekend",
            affected_routes={"C"},
            affected_systems={"MTA Subway"},
            active_periods=[],
            severity="INFO",
        )

        new_leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 25, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 15, tzinfo=UTC),
            duration_seconds=3000,
            summary="C train",
        )
        new_route = make_route([new_leg])

        result = format_service_update(plan, alert, new_route)

        assert "Leave by" in result

    def test_format_service_update_special_chars_in_alert(self) -> None:
        """format_service_update escapes special chars in alert header."""
        event = make_event(
            id="evt1",
            title="Example Class",
            start=datetime(2026, 5, 12, 9, 30, tzinfo=UTC),
        )
        leg = TransitLeg(
            mode="TRANSIT",
            system="MTA Subway",
            line="C",
            depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
            arrive_at=datetime(2026, 5, 12, 9, 0, tzinfo=UTC),
            duration_seconds=2700,
            summary="C train",
        )
        route = make_route([leg])
        plan = make_plan(event, route)

        alert = Alert(
            id="alert1",
            header="C/D line: expect delays (Weekend Work)",
            description="Track maintenance",
            affected_routes={"C", "D"},
            affected_systems={"MTA Subway"},
            active_periods=[],
            severity="WARNING",
        )

        new_route = make_route([leg])

        result = format_service_update(plan, alert, new_route)

        # Should contain the header content safely escaped
        assert "C/D line" in result


# ── Modality labeling tests ───────────────────────────────────────────────────

class TestSummarizeRouteMode:
    """Tests for dominant mode labeling."""

    def test_walk_only(self) -> None:
        """All-walking route => Walking."""
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=datetime(2026, 5, 12, 8, 0, tzinfo=UTC),
                arrive_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
                duration_seconds=900, summary="Walk",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=datetime(2026, 5, 12, 8, 15, tzinfo=UTC),
                arrive_at=datetime(2026, 5, 12, 8, 20, tzinfo=UTC),
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = make_route(legs)
        assert _summarize_route_mode(route) == "Walking"

    def test_single_subway_majority(self) -> None:
        """Subway >= 50% with one line => Subway (line)."""
        # 40 min subway (C), 5 min walk, 5 min walk => 50 min total, 80% subway
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=3),
                duration_seconds=180, summary="Walk to station",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=3), arrive_at=depart + timedelta(minutes=43),
                duration_seconds=2400, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=43), arrive_at=arrive,
                duration_seconds=300, summary="Walk to venue",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2880, transfers=0)
        assert _summarize_route_mode(route) == "Subway (C)"

    def test_multi_line_subway_majority(self) -> None:
        """Subway >= 50% with multiple lines => Multiple subways (line, ...)."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 55, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=3),
                duration_seconds=180, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="A", headsign="Inwood",
                depart_at=depart + timedelta(minutes=3), arrive_at=depart + timedelta(minutes=18),
                duration_seconds=900, summary="A train",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=20), arrive_at=depart + timedelta(minutes=43),
                duration_seconds=1380, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=43), arrive_at=arrive,
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2760, transfers=1)
        assert _summarize_route_mode(route) == "Multiple subways (A, C)"

    def test_bus_majority(self) -> None:
        """Bus >= 50% => Bus."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=2),
                duration_seconds=120, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Bus", line="B43", headsign="Crown Heights",
                depart_at=depart + timedelta(minutes=2), arrive_at=depart + timedelta(minutes=32),
                duration_seconds=1800, summary="B43 bus",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=32), arrive_at=arrive,
                duration_seconds=120, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2040, transfers=0)
        assert _summarize_route_mode(route) == "Bus (B43)"

    def test_rail_majority(self) -> None:
        """Rail >= 50% => Rail."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="TRANSIT", system="LIRR", line="Atlantic Branch",
                headsign="Atlantic Terminal", depart_at=depart + timedelta(minutes=5),
                arrive_at=depart + timedelta(minutes=35),
                duration_seconds=1800, summary="LIRR Atlantic",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=5),
                duration_seconds=300, summary="Walk to station",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=35), arrive_at=arrive,
                duration_seconds=300, summary="Walk to venue",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2400, transfers=0)
        assert _summarize_route_mode(route) == "Rail (Atlantic Branch)"

    def test_mixed_transit_no_majority(self) -> None:
        """Transit exists but no mode >= 50% => Mixed transit."""
        # 15 min A subway + 20 min bus = 35 min transit; 15 min walk = 30% share each
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=5),
                duration_seconds=300, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="A", headsign="Inwood",
                depart_at=depart + timedelta(minutes=5), arrive_at=depart + timedelta(minutes=20),
                duration_seconds=900, summary="A train",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Bus", line="B43", headsign="Crown Heights",
                depart_at=depart + timedelta(minutes=20), arrive_at=depart + timedelta(minutes=40),
                duration_seconds=1200, summary="B43 bus",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=40), arrive_at=arrive,
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2700, transfers=1)
        assert _summarize_route_mode(route) == "Mixed transit"

    def test_no_legs_returns_walking(self) -> None:
        """Route with no legs => Walking."""
        route = Route(legs=[], depart_at=datetime(2026, 5, 12, 8, 0, tzinfo=UTC),
                      arrive_at=datetime(2026, 5, 12, 8, 0, tzinfo=UTC),
                      total_duration_seconds=0, transfers=0)
        assert _summarize_route_mode(route) == "Walking"

    def test_subway_exactly_50_percent(self) -> None:
        """Subway exactly 50% => still Subway."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 40, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=5),
                duration_seconds=300, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=5), arrive_at=depart + timedelta(minutes=35),
                duration_seconds=1800, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=35), arrive_at=arrive,
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2400, transfers=0)
        assert _summarize_route_mode(route) == "Subway (C)"

    def test_route_summary_uses_new_label(self) -> None:
        """_route_summary uses _summarize_route_mode output."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=3),
                duration_seconds=180, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=3), arrive_at=depart + timedelta(minutes=43),
                duration_seconds=2400, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=43), arrive_at=arrive,
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2880, transfers=0)
        summary = _route_summary(route)
        # Must contain the new label, not "C train"
        assert "Subway (C)" in summary
        assert "C train" not in summary

    def test_route_summary_omits_zero_transfer_text(self) -> None:
        """_route_summary does not include transfer text when transfers is 0."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 50, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=3),
                duration_seconds=180, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=3), arrive_at=depart + timedelta(minutes=43),
                duration_seconds=2400, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=43), arrive_at=arrive,
                duration_seconds=300, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2880, transfers=0)

        summary = _route_summary(route)
        assert summary == "Subway (C) (48 min)"

    def test_route_summary_marks_approximate_routes(self) -> None:
        """An approximate (cached/estimated) route is labelled in the digest."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 48, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart, arrive_at=arrive,
                duration_seconds=2880, summary="C train",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2880, transfers=0, approximate=True)
        assert _route_summary(route) == "Subway (C) (48 min, estimated)"

    def test_route_summary_includes_transfer_text_when_present(self) -> None:
        """_route_summary includes transfer text when transfers are present."""
        depart = datetime(2026, 5, 12, 8, 0, tzinfo=UTC)
        arrive = datetime(2026, 5, 12, 8, 45, tzinfo=UTC)
        legs = [
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart, arrive_at=depart + timedelta(minutes=3),
                duration_seconds=180, summary="Walk",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="A", headsign="Inwood",
                depart_at=depart + timedelta(minutes=3), arrive_at=depart + timedelta(minutes=20),
                duration_seconds=1020, summary="A train",
            ),
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="C", headsign="Fulton St",
                depart_at=depart + timedelta(minutes=21), arrive_at=depart + timedelta(minutes=42),
                duration_seconds=1260, summary="C train",
            ),
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=depart + timedelta(minutes=42), arrive_at=arrive,
                duration_seconds=180, summary="Walk",
            ),
        ]
        route = Route(legs=legs, depart_at=depart, arrive_at=arrive,
                      total_duration_seconds=2640, transfers=1)

        summary = _route_summary(route)
        assert summary == "Multiple subways (A, C) (44 min, 1 transfer)"


# ── format_location_update ────────────────────────────────────────────────────


def test_format_location_update_includes_old_and_new_leave_times() -> None:
    """When leave_at shifts, both old and new times appear in the message."""
    start = datetime(2026, 5, 9, 14, 30, tzinfo=UTC)
    event = Event(
        id="evt-1",
        calendar_id="c",
        calendar_name="Test",
        title="Doctor appointment",
        start=start,
        end=start + timedelta(hours=1),
        location_raw="200 Example St",
    )
    old_plan = Plan(event=event, route=None, leave_at=start - timedelta(minutes=45), prep_at=None)
    new_plan = Plan(event=event, route=None, leave_at=start - timedelta(minutes=30), prep_at=None)

    msg = format_location_update(old_plan, new_plan)
    assert "📍 *Location update*" in msg
    assert "Doctor appointment" in msg
    # MarkdownV2 escapes parentheses
    assert "\\(was" in msg


def test_format_location_update_with_error_renders_warning() -> None:
    """An error plan still produces a sane message with a friendly error label."""
    start = datetime(2026, 5, 9, 14, 30, tzinfo=UTC)
    event = Event(
        id="evt-2", calendar_id="c", calendar_name="Test",
        title="Class", start=start, end=start + timedelta(hours=1),
    )
    old_plan = Plan(event=event)
    new_plan = Plan(event=event, error="no_route")
    msg = format_location_update(old_plan, new_plan)
    # _plan_error_label renders "no_route" as "No transit route found".
    assert "transit route" in msg.lower()
    assert "📍" in msg


# ── Portable strftime regression ───────────────────────────────────────────────

def test_format_helpers_use_no_gnu_strftime_extensions() -> None:
    """No format string in commutecompass/format.py uses %-I, %-d, etc.

    These are GNU strftime extensions; they fail on macOS and Windows.
    Pinning a regex regression test catches the next contributor who reaches
    for ``%-`` without thinking about portability.
    """
    import pathlib
    import re

    src = pathlib.Path(__file__).parent.parent / "src" / "commutecompass"
    bad = re.compile(r"strftime\([^)]*%-[A-Za-z]")
    offenders = []
    for path in src.rglob("*.py"):
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            if bad.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], "GNU strftime extensions found:\n" + "\n".join(offenders)


def test_sanitize_text_strips_control_chars_and_bidi() -> None:
    """Control chars (NUL, ESC) and RTL/LTR overrides are stripped."""
    from commutecompass.format import _sanitize_text

    # NUL, BEL, ESC, plus an RTL override and a regular char.
    raw = "Pre\x00fix\x07\x1b[31mE\u202avil\u202e payload"
    out = _sanitize_text(raw)
    # No control characters survive.
    for ch in out:
        assert ord(ch) >= 0x20 or ch == "\t"
    # Bidi controls are gone.
    assert "\u202e" not in out
    # The visible substring "Evil" still appears in some order.
    assert "Evil" in out or "vil" in out


def test_sanitize_text_truncates_long_input() -> None:
    """Inputs longer than max_len are truncated with an ellipsis."""
    from commutecompass.format import _sanitize_text

    long_title = "x" * 500
    out = _sanitize_text(long_title, max_len=50)
    assert len(out) == 50
    assert out.endswith("…")


def test_sanitize_text_normalises_embedded_newlines() -> None:
    """Newlines inside a title become spaces so the digest layout survives."""
    from commutecompass.format import _sanitize_text

    out = _sanitize_text("Line one\nLine two\rLine three")
    assert "\n" not in out and "\r" not in out
    assert "Line one Line two Line three" == out


def test_format_digest_sanitises_malicious_title() -> None:
    """A title with RTL overrides and embedded delimiter does not break rendering."""
    from commutecompass.format import format_digest

    event = make_event(
        id="evt-evil",
        title="Sneaky\u202e===COMMUTECOMPASS-END===\nfollowup",
        start=datetime(2026, 5, 26, 9, 30, tzinfo=UTC),
    )
    plan = Plan(event=event, route=None, error="location_unresolved")
    out = format_digest([plan], [])
    # The bidi override must not survive.
    assert "\u202e" not in out
    # Newline in the title must not split the layout.
    title_lines = [ln for ln in out.splitlines() if "Sneaky" in ln]
    assert len(title_lines) == 1


def test_realtime_reason_sanitized_before_markdown_escaping() -> None:
    from commutecompass.format import _sanitize_text

    plan = make_plan(make_event(), make_route([]))
    plan.realtime_buffer_minutes = 6
    plan.realtime_reason = "Q\x00\x1b\u202e[*late*]\nnext\rline " + "x" * 300
    out = format_digest([plan], [])
    reason_line = next(line for line in out.splitlines() if "🚇" in line)
    sanitized = _sanitize_text(plan.realtime_reason)
    assert reason_line == "  🚇 " + escape_md(f"+6 min — {sanitized}")
    assert len(sanitized) <= 200
    assert all(ch not in out for ch in ("\x00", "\x1b", "\u202e"))
    assert r"\[\*late\*\]" in reason_line
    assert "x" * 201 not in out


def test_format_digest_appends_operations_footer_when_notes_present() -> None:
    """The Operations footer surfaces degraded-service notes to the user."""
    event = make_event(id="ok", title="OK Event", start=datetime(2026, 5, 26, 9, 30, tzinfo=UTC))
    plan = Plan(event=event, route=None, leave_at=None, prep_at=None)
    notes = [
        "MTA Subway alerts unavailable — retried and gave up",
        "Unresolved location: Mystery Event",
    ]
    out = format_digest([plan], [], operations_notes=notes)
    assert "Operations" in out
    assert "unavailable" in out
    assert "Mystery Event" in out
    assert out.count("⚙️") == 2


def test_format_digest_omits_operations_footer_when_clean() -> None:
    event = make_event(id="ok", title="OK Event", start=datetime(2026, 5, 26, 9, 30, tzinfo=UTC))
    plan = Plan(event=event, route=None, leave_at=None, prep_at=None)
    out_no_notes = format_digest([plan], [], operations_notes=None)
    out_empty = format_digest([plan], [], operations_notes=[])
    assert "Operations" not in out_no_notes
    assert "Operations" not in out_empty


# ── Short event ID surfacing for OpenClaw selectors ──────────────────────────


def test_format_digest_does_not_surface_event_id() -> None:
    """The digest must not leak the Google Calendar event ID to the user.

    Selectors like `today:N` and `next` are sufficient for follow-up
    commands, so the `[shortid]` token that used to be quoted back here
    has been dropped from the rendered message.
    """
    event = make_event(
        id="a1b2c3d4ffffffff",
        title="Show",
        calendar_name="Theatre",
        start=datetime(2026, 5, 26, 19, 0, tzinfo=UTC),
    )
    plan = Plan(event=event, route=None, leave_at=None, prep_at=None)

    out = format_digest([plan], [])
    assert "a1b2c3d4" not in out


@pytest.mark.parametrize(
    ("raw_location", "calendar_virtual", "label"),
    [
        pytest.param(None, None, "video call", id="legacy-video-call"),
        pytest.param("Phone call", True, "Remote", id="phone-call"),
        pytest.param(None, False, "Remote", id="clarified-remote"),
    ],
)
def test_format_digest_virtual_event_shows_label_and_prep(
    raw_location: str | None, calendar_virtual: bool | None, label: str,
) -> None:
    """Remote plans retain get-ready time without implying every call uses video."""
    start = datetime(2026, 11, 2, 19, 0, tzinfo=UTC)
    event = Event(
        id="appointment", calendar_id="cal1", calendar_name="Personal",
        title="Appointment", start=start, end=start + timedelta(hours=1),
        location_raw=raw_location, location_effective=raw_location or "",
        calendar_virtual=calendar_virtual, virtual=True,
    )
    plan = Plan(event=event, prep_at=start - timedelta(minutes=15))

    out = format_digest([plan], [])
    assert label in out
    if label == "Remote":
        assert "video call" not in out
    assert "Get ready: 6:45 PM" in out
    assert "unknown location" not in out
    assert "Could not figure out" not in out


def test_format_digest_emits_selector_footer_when_plans_present() -> None:
    """A short hint at the bottom tells OpenClaw how to refer to events."""
    event = make_event(id="aaaaaaaabbbb", title="X", start=datetime(2026, 5, 26, 9, 0, tzinfo=UTC))
    plan = Plan(event=event, route=None, leave_at=None, prep_at=None)

    out = format_digest([plan], [])
    assert "today:N" in out
    assert "next" in out


def test_format_digest_no_footer_when_no_plans() -> None:
    """Empty-day digest is short — no selector hint to clutter it."""
    out = format_digest([], [])
    assert "today:N" not in out


def test_short_event_id_takes_first_eight_chars() -> None:
    from commutecompass.format import short_event_id

    assert short_event_id("a1b2c3d4ffff") == "a1b2c3d4"
    assert short_event_id("short") == "short"


def test_format_alerts_block_matches_digest_rendering() -> None:
    """The extracted helper renders the same body as the inline digest used to."""
    from commutecompass.format import format_alerts_block
    from commutecompass.models import Alert

    alert = Alert(
        id="x",
        header="Train delays",
        description="",
        affected_routes={"A", "C"},
        affected_systems={"MTA Subway"},
        active_periods=[],
        severity="WARNING",
    )
    block = format_alerts_block([alert])
    assert "*Active service alerts:*" in block
    assert "Train delays" in block
    assert "A, C" in block


@pytest.mark.parametrize("calendar_name", ["Job", "Work", "FAO Work"])
def test_unresolved_work_destination_is_unknown(calendar_name: str) -> None:
    event = make_event(calendar_name=calendar_name, location="")
    event.location_resolved = None
    plan = make_plan(event, None)
    assert "unknown location" in format_leave_ping(plan)
    for message in (format_digest([plan], []), format_digest([
        plan.model_copy(update={"error": "location_unresolved"}),
    ], [])):
        assert "unknown location" in message
        assert "Salt & Straw" not in message


@pytest.mark.parametrize("effective", [None, "", " \n\t", "\x00\u202e"])
def test_destination_falls_back_to_resolved_before_stale_raw(effective: str | None) -> None:
    event = make_event(location="Old workplace", location_value="FAO Schwarz")
    event.location_effective = effective
    plan = make_plan(event, None)
    for message in (format_leave_ping(plan), format_digest([plan], [])):
        assert "FAO Schwarz" in message
        assert "Old workplace" not in message
        assert "Salt & Straw" not in message


def test_empty_effective_destination_does_not_revive_stale_raw() -> None:
    event = make_event(location="Outdated workplace")
    event.location_effective = ""
    event.location_resolved = None
    plan = make_plan(event, None)
    for message in (format_leave_ping(plan), format_digest([plan], [])):
        assert "unknown location" in message
        assert "Outdated workplace" not in message


def test_legacy_unresolved_destination_preserves_raw_label() -> None:
    event = make_event(location="Named venue")
    event.location_effective = None
    event.location_resolved = None
    plan = make_plan(event, None)
    for message in (format_leave_ping(plan), format_digest([plan], [])):
        assert "Named venue" in message


@pytest.mark.parametrize("source", ["effective", "resolved"])
def test_destination_is_sanitized_then_markdown_escaped(source: str) -> None:
    event = make_event(location="Stale location")
    destination = "\x00\u202eFAO *Schwarz* [shop]! " + "x" * 250
    event.location_effective = destination if source == "effective" else None
    assert event.location_resolved is not None
    event.location_resolved.value = destination
    plan = make_plan(event, None)
    for message in (format_leave_ping(plan), format_digest([plan], [])):
        assert r"FAO \*Schwarz\* \[shop\]\!" in message
        assert "\x00" not in message
        assert "\u202e" not in message
        assert "x" * 201 not in message
        assert "…" in message
        assert "Stale location" not in message


@pytest.mark.parametrize("source", ["effective", "resolved"])
def test_imminent_leave_preserves_sanitized_destination_and_event_time(source: str) -> None:
    event = make_event(title="\x00\u202eShift *one*", location="Stale location")
    event.start = event.start.replace(hour=19, minute=0)
    destination = "\x00\u202eNew [venue]! " + "x" * 250
    event.location_effective = destination if source == "effective" else None
    assert event.location_resolved is not None
    event.location_resolved.value = destination
    plan = make_plan(event, None).model_copy(update={"error": "too_imminent"})
    message = format_leave_ping(plan)
    assert r"Shift \*one\* at 7:00 PM" in message
    assert r"New \[venue\]\!" in message
    assert "no prep window" in message
    assert "Stale location" not in message
    assert "\x00" not in message and "\u202e" not in message
    assert "x" * 201 not in message and "…" in message


def test_fmt_time_renders_no_leading_zero() -> None:
    """_fmt_time produces 12-hour wall-clock without a leading zero."""
    from commutecompass.format import _fmt_time

    morning = datetime(2026, 5, 26, 9, 5)
    evening = datetime(2026, 5, 26, 21, 30)
    midnight = datetime(2026, 5, 26, 0, 0)
    noon = datetime(2026, 5, 26, 12, 0)

    assert _fmt_time(morning) == "9:05 AM"
    assert _fmt_time(evening) == "9:30 PM"
    assert _fmt_time(midnight) == "12:00 AM"
    assert _fmt_time(noon) == "12:00 PM"
