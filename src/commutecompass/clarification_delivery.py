"""Best-effort job integration for location clarification."""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from commutecompass import clarification
from commutecompass.format import _fmt_time, _sanitize_text, escape_md
from commutecompass.timeutil import to_nyc

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from commutecompass.models import Plan
    from commutecompass.notify import Notifier
    from commutecompass.store import Store

logger = logging.getLogger(__name__)


def observe_window(
    store: Store, plans: list[Plan], start: datetime, end: datetime, fetched_at: datetime,
    *, initialize_empty: bool = False,
) -> None:
    """Discover questions from a successful calendar snapshot without blocking the job."""
    try:
        if initialize_empty and not plans:
            # plan_window does not open a store for an empty snapshot.
            store.init_schema()
        clarification.observe(store, plans, start, end, fetched_at)
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        logger.warning("Location clarification observation failed (%s)", type(exc).__name__)


def format_question(question: clarification.Question) -> str:
    """Identify the occurrence without echoing raw locations or conference URLs."""
    event = question.event
    title = _sanitize_text(event.display_title).strip() or "Untitled event"
    calendar = _sanitize_text(event.calendar_name).strip()
    start = to_nyc(event.start)
    when = f"{start:%a %b} {start.day}, {_fmt_time(start)} {start:%Z}"
    context = f"{when} · {calendar}" if calendar else when
    code = _sanitize_text(question.code)
    return escape_md(
        f"Where is {title}?\n{context}\n"
        f"Reply {code} remote or {code} at <address or venue>."
    )


def deliver_one(
    store: Store, notifier: Notifier, now: datetime, clock: Callable[[], datetime],
) -> None:
    """Send at most one leased question. Claim owns mute, retry and expiry eligibility."""
    try:
        question = clarification.claim(store, now)
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("Location clarification claim failed (%s)", type(exc).__name__)
        return
    if question is None:
        return

    try:
        # In stdout mode success acknowledges output to the relay, not end delivery.
        sent = notifier.send(format_question(question))
    except Exception as exc:  # noqa: BLE001 — delivery must not abort poll or skip lease completion
        logger.warning("Location clarification send raised (%s)", type(exc).__name__)
        sent = False
    if not sent:
        logger.warning("Location clarification delivery failed")
    try:
        clarification.finish(store, question.token, sent, clock())
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("Location clarification finish failed (%s)", type(exc).__name__)
