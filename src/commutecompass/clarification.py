"""Durable, explicitly scoped replies to unresolved calendar locations."""

from __future__ import annotations

import hashlib
import json
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from commutecompass.models import Event

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

    from commutecompass.models import Plan
    from commutecompass.store import Store

_LEASE = timedelta(seconds=60)
_MAX_ATTEMPTS = 3


def _instant(value: datetime) -> str:
    # Same offset and precision make SQLite text ordering exact across DST folds.
    if value.utcoffset() is None:
        raise ValueError("Clarification timestamps must be timezone-aware.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _fingerprint(raw: str | None) -> str:
    label = unicodedata.normalize("NFC", " ".join((raw or "").casefold().split()))
    return hashlib.sha256(label.encode()).hexdigest() if label else ""


def _selector(event: Event, scope: str) -> str | None:
    label = _fingerprint(event.location_raw)
    parts: tuple[str, ...]
    if scope == "once":
        parts = (scope, event.calendar_id, event.id, _instant(event.start), label)
    elif scope == "series" and label and event.recurring_event_id:
        parts = (scope, event.calendar_id, event.recurring_event_id, label)
    elif scope == "always" and label:
        parts = (scope, label)
    else:
        return None
    return json.dumps(parts, separators=(",", ":"))


@dataclass(frozen=True)
class Rule:
    id: str
    revision: int
    scope: str
    destination: str | None
    event: Event

    def matches(self, event: Event) -> bool:
        selector = _selector(self.event, self.scope)
        return selector is not None and selector == _selector(event, self.scope)


@dataclass(frozen=True)
class Question:
    code: str
    event: Event
    token: str = ""


def _occurrence(event: Event) -> str:
    selector = _selector(event, "once")
    assert selector is not None
    return selector


def _original(event: Event) -> Event:
    """Use a calendar snapshot, not the previous planner's effective decision."""
    return event.model_copy(update={
        "virtual": event.virtual if event.calendar_virtual is None else event.calendar_virtual,
        "calendar_virtual": None,
        "location_effective": None,
        "location_resolved": None,
    })


def _same_question(left: Event, right: Event) -> bool:
    return (
        _occurrence(left) == _occurrence(right)
        and _instant(left.end) == _instant(right.end)
        and left.title == right.title
        and left.recurring_event_id == right.recurring_event_id
        and left.virtual == right.virtual
    )


def _rule(row: tuple[str, int, str, str | None, str]) -> Rule:
    rule_id, revision, scope, destination, event_json = row
    return Rule(rule_id, revision, scope, destination, Event.model_validate_json(event_json))


def _lookup(conn: sqlite3.Connection, event: Event) -> Rule | None:
    row = conn.execute(
        """SELECT id, revision, scope, destination, event_json FROM clarification_rules
           WHERE selector IN (?, ?, ?)
           ORDER BY CASE scope WHEN 'once' THEN 0 WHEN 'series' THEN 1 ELSE 2 END
           LIMIT 1""",
        (_occurrence(event), _selector(event, "series"), _selector(event, "always")),
    ).fetchone()
    return None if row is None else _rule(row)


def lookup(store: Store, event: Event) -> Rule | None:
    """Return the most specific decision matching the original calendar input."""
    with store._connect() as conn:
        return _lookup(conn, event)


def rules(store: Store) -> list[Rule]:
    with store._connect() as conn:
        return [_rule(row) for row in conn.execute(
            "SELECT id, revision, scope, destination, event_json FROM clarification_rules "
            "ORDER BY selector",
        )]


def questions(store: Store, now: datetime) -> list[Question]:
    """Unanswered, unexpired questions, including already delivered prompts."""
    with store._connect() as conn:
        return [Question(code, Event.model_validate_json(event_json)) for code, event_json in
                conn.execute(
                    "SELECT code, event_json FROM clarification_questions "
                    "WHERE event_start > ? AND answer_rule_id IS NULL ORDER BY event_start, code",
                    (_instant(now),),
                )]


def question(store: Store, code: str, now: datetime) -> Question:
    """Read a current question, including a receipt for an identical reply retry."""
    with store._connect() as conn:
        row = conn.execute(
            """SELECT q.code, q.event_json FROM clarification_questions AS q
               LEFT JOIN clarification_rules AS r
                 ON r.id = q.answer_rule_id AND r.revision = q.answer_revision
               WHERE q.code = ? AND q.event_start > ?
                 AND (q.answer_rule_id IS NULL OR r.id IS NOT NULL)""",
            (code.strip().upper(), _instant(now)),
        ).fetchone()
    if row is None:
        raise ValueError("Unknown, changed, or expired location question.")
    return Question(row[0], Event.model_validate_json(row[1]))


def _insert_question(conn: sqlite3.Connection, key: str, event: Event) -> None:
    for _ in range(5):
        changed = conn.execute(
            """INSERT INTO clarification_questions
                 (code, occurrence, event_id, event_start, event_json)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(code) DO NOTHING""",
            (secrets.token_hex(6).upper(), key, event.id, _instant(event.start),
             event.model_dump_json()),
        ).rowcount
        if changed:
            return
    raise RuntimeError("Could not allocate a location clarification code.")


def observe(store: Store, plans: list[Plan], start: datetime, end: datetime, now: datetime) -> None:
    """Reconcile future questions from a complete successful half-open calendar window.

    ``now`` is the fetch start, so a late result cannot undo a newer successful
    observation, including if the newer result found no events.
    """
    first, last, observed = _instant(start), _instant(end), _instant(now)
    if first >= last:
        raise ValueError("Invalid clarification observation window.")
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        newer = conn.execute(
            """SELECT window_start, window_end FROM clarification_windows
               WHERE window_start < ? AND window_end > ? AND observed_at > ?""",
            (last, first, observed),
        ).fetchall()

        def current(when: str) -> bool:
            return first <= when < last and not any(lo <= when < hi for lo, hi in newer)

        fresh = {_occurrence(plan.event): plan for plan in plans
                 if current(_instant(plan.event.start)) and _instant(plan.event.start) > observed}
        _observe_questions(conn, fresh, current, first, last, observed)
        conn.execute(
            """INSERT INTO clarification_windows (window_start, window_end, observed_at)
               VALUES (?, ?, ?) ON CONFLICT(window_start, window_end) DO UPDATE SET
                 observed_at = excluded.observed_at WHERE excluded.observed_at > observed_at""",
            (first, last, observed),
        )


def _observe_questions(
    conn: sqlite3.Connection, fresh: dict[str, Plan], current: Callable[[str], bool],
    first: str, last: str, observed: str,
) -> None:
    conn.execute("DELETE FROM clarification_questions WHERE event_start <= ?", (observed,))
    conn.execute("DELETE FROM clarification_windows WHERE window_end <= ?", (observed,))
    existing = conn.execute(
        """SELECT code, occurrence, event_start, event_json, answer_rule_id, answer_revision
           FROM clarification_questions WHERE event_start >= ? AND event_start < ?""",
        (first, last),
    ).fetchall()
    for code, key, when, event_json, answer_id, answer_revision in existing:
        if not current(when):
            continue
        plan = fresh.get(key)
        if plan is not None and _retain_question(conn, plan, event_json, answer_id, answer_revision):
            del fresh[key]
        else:
            conn.execute("DELETE FROM clarification_questions WHERE code = ?", (code,))
    for key, plan in fresh.items():
        if (plan.error == "location_unresolved" and not plan.event.location_overridden
                and _lookup(conn, plan.event) is None):
            _insert_question(conn, key, _original(plan.event))


def _retain_question(
    conn: sqlite3.Connection, plan: Plan, event_json: str,
    answer_id: str | None, answer_revision: int | None,
) -> bool:
    if (plan.event.location_overridden
            or not _same_question(Event.model_validate_json(event_json), _original(plan.event))):
        return False
    if answer_id is not None:
        return conn.execute(
            "SELECT 1 FROM clarification_rules WHERE id = ? AND revision = ?",
            (answer_id, answer_revision),
        ).fetchone() is not None
    return plan.error == "location_unresolved" or (plan.error or "").startswith("internal_error:")


def claim(store: Store, now: datetime) -> Question | None:
    """Atomically lease one nonmuted prompt. Attempts count even after a crash."""
    instant = _instant(now)
    deadline = _instant(now.astimezone(UTC) + _LEASE)
    token = uuid4().hex
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """UPDATE clarification_questions SET claim_token = ?, lease_until = ?,
                 attempts = attempts + 1 WHERE code = (
                   SELECT q.code FROM clarification_questions AS q
                   WHERE q.event_start > ? AND q.answer_rule_id IS NULL AND q.delivered = 0
                     AND q.attempts < ? AND (q.lease_until IS NULL OR q.lease_until <= ?)
                     AND NOT EXISTS (
                       SELECT 1 FROM event_mutes AS m WHERE m.event_id = q.event_id
                         AND (m.expires_at IS NULL OR julianday(m.expires_at) > julianday(?))
                     )
                   ORDER BY q.event_start, q.code LIMIT 1
                 ) RETURNING code, event_json""",
            (token, deadline, instant, _MAX_ATTEMPTS, instant, instant),
        ).fetchone()
        return Question(row[0], Event.model_validate_json(row[1]), token) if row else None


def finish(store: Store, token: str, success: bool, now: datetime) -> None:
    """Acknowledge only the current lease; failure waits for its retry deadline."""
    instant = _instant(now)
    with store._connect() as conn:
        conn.execute(
            """UPDATE clarification_questions SET claim_token = NULL, delivered = ?
               WHERE claim_token = ? AND lease_until > ? AND event_start > ?""",
            (success, token, instant, instant),
        )


def _destination(value: str | None) -> str | None:
    if value is None:
        return None
    destination = value.strip()
    if not destination:
        raise ValueError("A physical destination cannot be empty.")
    return destination


def _queue(conn: sqlite3.Connection, selector: str, rule: Rule) -> None:
    conn.execute(
        """INSERT INTO clarification_pending (selector, id, revision, scope, destination, event_json)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(selector) DO UPDATE SET
             id = excluded.id, revision = excluded.revision, scope = excluded.scope,
             destination = excluded.destination, event_json = excluded.event_json""",
        (selector, rule.id, rule.revision, rule.scope, rule.destination, rule.event.model_dump_json()),
    )
    conn.execute("UPDATE clarification_generation SET generation = generation + 1 WHERE id = 1")


def _invalidate_covered(conn: sqlite3.Connection, rule: Rule, now: str) -> None:
    rows = conn.execute(
        "SELECT code, event_json FROM clarification_questions "
        "WHERE event_start > ? AND answer_rule_id IS NULL",
        (now,),
    ).fetchall()
    conn.executemany(
        "DELETE FROM clarification_questions WHERE code = ?",
        [(code,) for code, event_json in rows if rule.matches(Event.model_validate_json(event_json))],
    )


def answer(
    store: Store, code: str, event: Event, scope: str, destination: str | None, now: datetime,
) -> Rule:
    """Save a freshly verified reply, or return the unchanged rule on an identical retry."""
    code, destination, instant = code.strip().upper(), _destination(destination), _instant(now)
    selector = _selector(event, scope)
    if selector is None:
        raise ValueError("Invalid scope for this location question.")
    if event.location_overridden:
        raise ValueError("A configured location override takes precedence.")
    snapshot = _original(event)
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT event_json, answer_rule_id, answer_revision FROM clarification_questions "
            "WHERE code = ? AND event_start > ?",
            (code, instant),
        ).fetchone()
        if row is None or not _same_question(Event.model_validate_json(row[0]), snapshot):
            raise ValueError("Unknown, changed, or expired location question.")

        current = _lookup(conn, event)
        if row[1] is not None or current is not None:
            if (current is not None and (current.id, current.revision) == (row[1], row[2])
                    and (current.scope, current.destination) == (scope, destination)):
                return current
            raise ValueError("The question has already been answered or superseded.")

        rule = Rule(uuid4().hex, 1, scope, destination, snapshot)
        conn.execute(
            """INSERT INTO clarification_rules
                 (selector, id, revision, scope, destination, event_json) VALUES (?, ?, ?, ?, ?, ?)""",
            (selector, rule.id, rule.revision, scope, destination, snapshot.model_dump_json()),
        )
        conn.execute(
            """UPDATE clarification_questions SET answer_rule_id = ?, answer_revision = ?,
                 claim_token = NULL, lease_until = NULL WHERE code = ?""",
            (rule.id, rule.revision, code),
        )
        _invalidate_covered(conn, rule, instant)
        _queue(conn, selector, rule)
        return rule


def edit_rule(store: Store, id: str, revision: int, destination: str | None, now: datetime) -> Rule:
    destination, instant = _destination(destination), _instant(now)
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """UPDATE clarification_rules SET revision = revision + 1, destination = ?
               WHERE id = ? AND revision = ?
               RETURNING id, revision, scope, destination, event_json, selector""",
            (destination, id, revision),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown or stale location rule revision.")
        rule = _rule(row[:5])
        _invalidate_covered(conn, rule, instant)
        _queue(conn, row[5], rule)
        return rule


def forget_rule(store: Store, id: str, revision: int, now: datetime) -> None:
    instant = _instant(now)
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """DELETE FROM clarification_rules WHERE id = ? AND revision = ?
               RETURNING id, revision, scope, destination, event_json, selector""",
            (id, revision),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown or stale location rule revision.")
        conn.execute(
            "DELETE FROM clarification_questions WHERE answer_rule_id = ? OR event_start <= ?",
            (id, instant),
        )
        _queue(conn, row[5], _rule(row[:5]))


def pending(store: Store) -> tuple[int, list[Rule]] | None:
    """Read one atomic generation snapshot, including deleted rule selectors."""
    with store._connect() as conn:
        rows = conn.execute(
            """SELECT g.generation, p.id, p.revision, p.scope, p.destination, p.event_json
               FROM clarification_generation AS g CROSS JOIN clarification_pending AS p
               WHERE g.id = 1 ORDER BY p.selector""",
        ).fetchall()
    return (rows[0][0], [_rule(row[1:]) for row in rows]) if rows else None


def complete(store: Store, generation: int) -> None:
    """A stale worker cannot clear this or any later generation's mutations."""
    with store._connect() as conn:
        conn.execute(
            "DELETE FROM clarification_pending WHERE ("
            "SELECT generation FROM clarification_generation WHERE id = 1) = ?",
            (generation,),
        )
