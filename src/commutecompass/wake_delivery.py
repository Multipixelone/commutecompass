"""Wake v1. Only the alarm loop writes the ledger; readers get detached copies."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from commutecompass.alarm_contract import MANUAL_SNOOZE_SECONDS, format_utc

if TYPE_CHECKING:
    from commutecompass.alarm import WakeResult
    from commutecompass.alarm_daemon import DaemonState, Inputs, Settings

Doc = dict[str, Any]
Reply = tuple[int, Doc]
HORIZON = timedelta(hours=48)
TTL = timedelta(seconds=180)
SKEW = timedelta(seconds=5)
LIFETIME = timedelta(seconds=30)
ECHO = ("request_id", "revision", "session_id", "ring_id", "phase", "action")


def rejected() -> Reply:
    return 409, {"version": 1, "error": "rejected"}


def unavailable() -> Reply:
    return 503, {"version": 1, "error": "unknown_outcome"}


@dataclass(frozen=True)
class Ledger:
    revision: int = 1
    # Key by original UTC instant, including when hidden by travel uncertainty.
    slots: dict[str, Doc] = field(default_factory=dict)
    sessions: list[Doc] = field(default_factory=list)
    registrations: dict[str, Doc] = field(default_factory=dict)
    requests: dict[str, Doc] = field(default_factory=dict)

    generation: str = ""
    silent: bool = False
    consumed: list[str] = field(default_factory=list)

    def scoped(self, generation: str, *, silent: bool) -> Ledger:
        """Retire old instructions and fence duplicate replies, retaining request IDs."""
        if not self.available or (self.generation == generation and self.silent == silent):
            return self
        terminals = [s for s in self.sessions if "ring_id" not in s]
        terminals.extend({"session_id": slot["live"]["session_id"], "status": "withdrawn"}
                         for slot in self.slots.values())
        return Ledger(
            revision=self.revision + bool(self.slots), generation=generation, silent=silent,
            sessions=terminals[-32:], requests={k: {"installation": None} for k in self.requests},
        )

    @property
    def available(self) -> bool:
        return 1 <= self.revision < 2**53

    @classmethod
    def blocked(cls) -> Ledger:
        # Out-of-wire-range sentinel survives ordinary desktop cache rewrites.
        return cls(revision=2**53)

    @classmethod
    def restore(cls, raw: object, legacy_generation: str = "") -> Ledger:
        # Never restart at revision one on malformed delivery metadata. Preserve
        # desktop scheduling and withhold wake publication until repaired.
        try:
            if not isinstance(raw, dict):
                raise TypeError
            legacy = {"revision", "sessions", "slots", "requests", "registrations"}
            if raw.keys() not in (legacy, legacy | {"generation", "silent", "consumed"}):
                raise ValueError
            if raw.keys() == legacy:
                raw = dict(raw, generation=legacy_generation)
            saved = cls(**raw)
            if (
                type(saved.revision) is not int
                or not 1 <= saved.revision < 2**53
                or not isinstance(saved.generation, str)
                or type(saved.silent) is not bool
                or not isinstance(saved.consumed, list)
                or not all(datetime.fromisoformat(key).tzinfo for key in saved.consumed)
                or not isinstance(saved.sessions, list)
                or len(saved.sessions) > 32
                or not all(
                    isinstance(value, dict)
                    for value in (saved.requests, saved.registrations, saved.slots)
                )
            ):
                raise ValueError
            for original, slot in saved.slots.items():
                if datetime.fromisoformat(original).tzinfo is None:
                    raise ValueError
                live = slot["live"]
                if live["status"] not in ("active", "pending") or not live["session_id"]:
                    raise ValueError
                for key in ("ring_at", "final_at"):
                    if datetime.fromisoformat(live[key]).tzinfo is None:
                        raise ValueError
            for session in saved.sessions:
                if not isinstance(session, dict) or not session.get("session_id"):
                    raise ValueError
                if session.get("status") not in ("completed", "withdrawn") and not any(
                    session == slot["live"] for slot in saved.slots.values()
                ):
                    raise ValueError
            return saved
        except (ValueError, KeyError, TypeError):
            return cls.blocked()

    def pull(self, installation: str, issued: datetime, now: datetime) -> Doc | None:
        if not issued <= now < issued + TTL or not self.available:
            return None
        for session in self.sessions:
            if "ring_at" not in session:
                continue
            at = datetime.fromisoformat(session["ring_at"])
            final = datetime.fromisoformat(session["final_at"])
            if (
                not now - HORIZON <= at <= final <= now + HORIZON
                or (session["status"] == "pending" and at <= now)
                or (session["phase"] != "final" and final <= now)
            ):
                return None  # A tick, not a read, must advance the revision.
        return {
            "version": 1,
            "installation_id": installation,
            "revision": self.revision,
            "issued_at": format_utc(issued),
            "expires_at": format_utc(issued + TTL),
            "coverage": "known" if self.sessions else "unknown",
            "sessions": deepcopy(self.sessions),
        }


def _slot(
    state: DaemonState,
    settings: Settings,
    inputs: Inputs,
    active: bool,
    old: Doc,
    source: str | None,
) -> Doc:
    original = state.active if active else state.pending
    deadline = state.deadline if active else state.pending_deadline
    budget = state.manual_snoozes if active else state.pending_manual_snoozes
    spent = state.snoozes if active else 0
    assert original is not None and deadline is not None
    end = deadline.astimezone(UTC)
    interval = MANUAL_SNOOZE_SECONDS
    if budget is None:
        assert settings.window is not None
        interval = int(settings.window.snooze.total_seconds())
        end -= settings.window.deadline_lead
    previous = old.get("live", {})
    final_id = (
        previous["final_ring_id"] if previous.get("final_at") == format_utc(end) else uuid4().hex
    )
    remaining = None if budget is None else max(0, budget - spent)
    at = original.astimezone(UTC)
    advanced = spent != old.get("spent", 0)
    if spent:
        if state.snooze_until is not None:
            at = state.snooze_until.astimezone(UTC)
        elif not advanced and previous:
            at = datetime.fromisoformat(previous["ring_at"])
        elif state.ring_started is not None:
            at = state.ring_started.astimezone(UTC)
    if at >= end or (active and state.phase == "final"):
        phase, ring, at, remaining = "final", final_id, end, 0
    else:
        phase = "snooze" if spent else "first"
        ring = previous.get("next_ring_id" if advanced else "ring_id") or uuid4().hex
    successor = None
    if remaining != 0:
        successor = (None if advanced else previous.get("next_ring_id")) or uuid4().hex
    if budget is not None:
        source = "manual"
    elif previous:
        source = previous["source"]
    elif inputs.wake_at and inputs.wake_at.astimezone(UTC) == original.astimezone(UTC):
        source = inputs.wake_source or source
    else:
        source = None
    sid = previous.get("session_id") or (
        state.session.id if active and state.session else uuid4().hex
    )
    live = {
        "session_id": sid,
        "status": "active" if active else "pending",
        "source": source or "calendar",
        "phase": phase,
        "ring_id": ring,
        "ring_at": format_utc(at),
        "final_ring_id": final_id,
        "final_at": format_utc(end),
        "sound": "shared",
        "snooze_seconds": interval,
        "remaining": remaining,
        "next_ring_id": successor,
    }
    return {"spent": spent, "live": live}


def project(
    state: DaemonState,
    settings: Settings,
    inputs: Inputs,
    now: datetime,
    *,
    discard: bool = False,
    source: str | None = None,
) -> Ledger:
    """Reconcile a scheduling tick, never interpreting omission as a withdrawal."""
    prior = state.delivery
    if not prior.available:
        return prior
    slots = dict(prior.slots)
    terminals = [s for s in prior.sessions if "ring_id" not in s]
    sessions: list[Doc] = []
    now = now.astimezone(UTC)
    for key, slot in prior.slots.items():
        item = slot["live"]
        ended = state.ended_wake
        completed = (
            ended is not None
            and format_utc(ended.original_at) == key
            and ended.reason in ("desktop_activity", "remote_confirmed")
        )
        skip = inputs.skipped_at and format_utc(inputs.skipped_at) == key
        clear = inputs.wake_known and inputs.wake_at is None
        replaced = (
            item["status"] == "pending"
            and inputs.wake_known
            and inputs.wake_at
            and format_utc(inputs.wake_at) != key
            and datetime.fromisoformat(key) > now
        )
        if (
            completed
            or discard
            or not state.enabled
            or (inputs.ha_ok and (skip or clear or replaced))
        ):
            terminals.append(
                {
                    "session_id": item["session_id"],
                    "status": "completed" if completed else "withdrawn",
                }
            )
            del slots[key]
        elif datetime.fromisoformat(item["final_at"]) < now - HORIZON:
            del slots[key]
    if state.enabled and state.travel_mode == "home":
        for active in (True, False):
            original = state.active if active else state.pending
            kind = state.active_kind if active else state.pending_kind
            deadline = state.deadline if active else state.pending_deadline
            budget = state.manual_snoozes if active else state.pending_manual_snoozes
            if kind != "wake" or original is None or deadline is None:
                continue
            if budget is None and (
                not settings.window
                or settings.window.snooze not in (timedelta(seconds=390), timedelta(seconds=600))
            ):
                continue  # No representation for other desktop policies in v1.
            key = format_utc(original)
            slot = _slot(state, settings, inputs, active, slots.get(key, {}), source)
            item = slot["live"]
            at, end = map(datetime.fromisoformat, (item["ring_at"], item["final_at"]))
            if not now - HORIZON <= at <= end <= now + HORIZON:
                continue
            if not active and (
                at <= now or (sessions and at <= datetime.fromisoformat(sessions[0]["final_at"]))
            ):
                continue
            slots[key] = slot
            sessions.append(item)
    sessions.extend(terminals[-(32 - len(sessions)) :])
    changed = sessions != prior.sessions
    return replace(
        prior,
        slots=slots,
        sessions=sessions,
        revision=prior.revision + changed,
        registrations={} if changed else prior.registrations,
    )


def _silent_update(ledger: Ledger, slots: dict[str, Doc], consumed: list[str],
                   *, completed: str | None = None) -> Ledger:
    sessions = [slot["live"] for _, slot in sorted(slots.items())]
    terminals = [s for s in ledger.sessions if "ring_id" not in s]
    for key, old in ledger.slots.items():
        if key not in slots or slots[key]["live"]["session_id"] != old["live"]["session_id"]:
            terminals.append({"session_id": old["live"]["session_id"],
                              "status": "completed" if key == completed else "withdrawn"})
    sessions.extend(terminals[-(32 - len(sessions)):])
    changed = sessions != ledger.sessions
    return replace(ledger, slots=slots, sessions=sessions, consumed=consumed,
                   revision=ledger.revision + changed,
                   registrations={} if changed else ledger.registrations)


def _final(item: Doc) -> Doc:
    return dict(item, phase="final", ring_id=item["final_ring_id"], ring_at=item["final_at"],
                remaining=0, next_ring_id=None)


def destination(ledger: Ledger, settings: Settings, inputs: Inputs, now: datetime,
                plan: WakeResult | None, *, enabled: bool, confirmed: bool) -> Ledger:
    """Advance only paired identities. A missing candidate never cancels a live final."""
    if not ledger.available:
        return ledger
    now = now.astimezone(UTC)
    skip = format_utc(inputs.skipped_at) if inputs.ha_ok and inputs.skipped_at else None
    consumed = [key for key in ledger.consumed if datetime.fromisoformat(key) >= now - HORIZON]
    if skip and skip not in consumed:
        consumed.append(skip)
    slots: dict[str, Doc] = {}
    for key, slot in ledger.slots.items():
        item = slot["live"]
        final = datetime.fromisoformat(item["final_at"])
        if not enabled or key == skip or final < now - HORIZON:
            if key not in consumed:
                consumed.append(key)
            continue
        if confirmed:
            if now >= datetime.fromisoformat(key):
                item = dict(item, status="active")
            if now >= final:
                item = _final(item)
        slots[key] = dict(slot, live=item)

    if (confirmed and enabled and inputs.ha_ok and inputs.enabled is True and plan
            and plan.source in ("calendar", "fallback", "manual")):
        first = plan.wake_at.astimezone(UTC)
        end = (plan.deadline_at or first).astimezone(UTC)
        interval = MANUAL_SNOOZE_SECONDS
        budget = plan.manual_snoozes if plan.source == "manual" else None
        if budget is None and plan.deadline_at and settings.window:
            end -= settings.window.deadline_lead
            interval = int(settings.window.snooze.total_seconds())
        key = format_utc(first)
        pending = slots.get(key, {}).get("live")
        # A manual edit can change the final or budget without moving the first ring.
        replace_pending = pending is not None and pending["status"] == "pending" and (
            pending["source"] != plan.source or pending["final_at"] != format_utc(end)
            or pending["remaining"] != (0 if first == end else budget)
            or pending["snooze_seconds"] != interval
        )
        if (key not in consumed and (key not in slots or replace_pending) and interval in (390, 600)
                and now - HORIZON <= first <= end <= now + HORIZON
                and end >= now - settings.stale_limit
                and not any(s["live"]["status"] == "active" and
                            datetime.fromisoformat(s["live"]["final_at"]) >= first
                            for s in slots.values())):
            # Replace a pending publication, never the active window it follows.
            slots = {k: s for k, s in slots.items() if s["live"]["status"] == "active"}
            live: Doc = {"session_id": uuid4().hex, "status": "pending" if first > now else "active",
                             "source": plan.source, "phase": "first", "ring_id": uuid4().hex,
                             "ring_at": key, "final_ring_id": uuid4().hex, "final_at": format_utc(end),
                             "sound": "shared", "snooze_seconds": interval, "remaining": budget,
                             "next_ring_id": uuid4().hex}
            slots[key] = {"live": _final(live) if first == end or now >= end else live, "spent": 0}
    # At most one active wake: a later due wake supersedes yesterday's final.
    active = sorted(k for k, slot in slots.items() if slot["live"]["status"] == "active")
    for old in active[:-1]:
        del slots[old]
        consumed.append(old)
    return _silent_update(ledger, slots, consumed)


def registration(
    ledger: Ledger, installation: str, body: Doc, now: datetime
) -> tuple[Ledger, Reply]:
    verified = datetime.fromisoformat(body["verified_at"])
    item = next((s for s in ledger.sessions if s["session_id"] == body["session_id"]), None)
    if (
        not -SKEW <= now - verified < LIFETIME
        or body["revision"] != ledger.revision
        or not item
        or "ring_id" not in item
    ):
        return ledger, rejected()
    required = {item["ring_id"]: item["ring_at"], item["final_ring_id"]: item["final_at"]}
    required = {k: v for k, v in required.items() if datetime.fromisoformat(v) > now}
    if not required or len(body["targets"]) > 2:
        return ledger, rejected()
    targets: dict[str, str] = {}
    for target in body["targets"]:
        at = datetime.fromisoformat(target["at"])
        if (
            not max(now, verified) < at <= now + HORIZON
            or target["ring_id"] in targets
            or format_utc(at) in targets.values()
        ):
            return ledger, rejected()
        targets[target["ring_id"]] = format_utc(at)
    sid = item["session_id"]
    key = f"{installation}:{sid}:{ledger.revision}"
    previous = ledger.registrations.get(key)
    confirmed = targets == required
    reply: Reply = (
        200,
        {
            "version": 1,
            "installation_id": installation,
            "revision": ledger.revision,
            "session_id": sid,
            "confirmed": confirmed,
            "required": [{"ring_id": k, "at": v} for k, v in required.items()],
        },
    )
    conflict = False
    if previous:
        high = datetime.fromisoformat(previous["verified_at"])
        if verified < high or (verified == high and previous["conflict"]):
            return ledger, rejected()
        if verified == high:
            if previous["targets"] == targets:
                return ledger, reply if previous["confirmed"] == confirmed else rejected()
            conflict = True
    record = {
        "verified_at": format_utc(verified),
        "targets": targets,
        "conflict": conflict,
        "confirmed": confirmed and not conflict,
    }
    updated = replace(ledger, registrations={**ledger.registrations, key: record})
    return updated, rejected() if conflict else reply


def decide_action(
    state: DaemonState, settings: Settings, installation: str, body: Doc, now: datetime
) -> tuple[DaemonState, Reply]:
    from commutecompass.alarm_daemon import Inputs, _advance_revision, _idle, _terminal

    ledger = state.delivery
    tap = datetime.fromisoformat(body["tapped_at"])
    expiry = datetime.fromisoformat(body["expires_at"])
    if not (tap <= now + SKEW and now < expiry and timedelta(0) < expiry - tap <= LIFETIME):
        return state, rejected()
    request = body["request_id"]
    previous = ledger.requests.get(request)
    if previous:
        if ledger.silent and (not state.enabled or any(
            s["session_id"] == body["session_id"] and s["status"] == "withdrawn"
            for s in ledger.sessions
        )):
            return state, rejected()
        if previous["installation"] == installation and previous["body"] == body:
            return state, (200, deepcopy(previous["reply"]))
        return state, rejected()
    if ledger.pull(installation, now, now) is None:
        return state, rejected()
    item = next((s for s in ledger.sessions if s["status"] == "active"), None)
    if (
        not item
        or body["revision"] != ledger.revision
        or state.travel_mode != ("away" if ledger.silent else "home")
        or not state.enabled
        or any(body[k] != item[k] for k in ("session_id", "ring_id", "phase"))
        or tap < datetime.fromisoformat(item["ring_at"])
    ):
        return state, rejected()
    final = datetime.fromisoformat(item["final_at"])
    snooze = body["action"] == "snooze" and body["confirmed"] is False
    dismiss = body["action"] == "dismiss_final" and body["confirmed"] is True
    if ledger.silent:
        key = next(k for k, slot in ledger.slots.items() if slot["live"] == item)
        slots = dict(ledger.slots)
        slot = slots.pop(key)
        if (snooze and item["next_ring_id"] and item["remaining"] != 0 and max(now, tap) < final
                and now >= datetime.fromisoformat(item["ring_at"])):
            until = tap + timedelta(seconds=item["snooze_seconds"])
            remaining = None if item["remaining"] is None else item["remaining"] - 1
            live = _final(item) if until >= final else dict(
                item, phase="snooze", ring_at=format_utc(until), ring_id=item["next_ring_id"],
                remaining=remaining, next_ring_id=uuid4().hex if remaining != 0 else None,
            )
            slots[key] = {"live": live, "spent": slot["spent"] + 1}
            projected = _silent_update(ledger, slots, ledger.consumed)
        elif dismiss and item["phase"] == "final" and now >= final:
            projected = _silent_update(ledger, slots, [*ledger.consumed, key], completed=key)
        else:
            return state, rejected()
        return _accepted(state, projected, installation, body, now)
    if (state.mode != "ringing" or state.active_kind != "wake" or not state.session
            or state.session.id != item["session_id"]):
        return state, rejected()
    if snooze:
        if (
            state.phase != "window"
            or not item["next_ring_id"]
            or max(now, tap) >= final
            or (state.manual_snoozes is not None and state.snoozes >= state.manual_snoozes)
        ):
            return state, rejected()
        until = min(tap + timedelta(seconds=item["snooze_seconds"]), final)
        ring = replace(state.ring, playback="stopped", checked_at=now) if state.ring else None
        updated = replace(
            state,
            mode="snoozed",
            snooze_until=until,
            snoozes=state.snoozes + 1,
            accepted_control_at=tap,
            ring=ring,
        )
    elif dismiss:
        if state.phase != "final" or item["phase"] != "final" or now < final:
            return state, rejected()
        updated = replace(
            _idle(state),
            session=None,
            ring=None,
            window_done_pending=now,
            ended_wake=_terminal(state.session, now, "remote_confirmed"),
        )
    else:
        return state, rejected()
    updated = _advance_revision(state, updated)
    projected = project(updated, settings, Inputs(ha_ok=False), now)
    return _accepted(state, projected, installation, body, now, updated=updated)


def _accepted(state: DaemonState, projected: Ledger, installation: str, body: Doc,
              now: datetime, *, updated: DaemonState | None = None) -> tuple[DaemonState, Reply]:
    ledger = state.delivery
    request = body["request_id"]
    pull = projected.pull(installation, now, now)
    if pull is None or projected.revision <= ledger.revision:
        return state, rejected()
    result = dict(version=1, outcome="accepted", state=pull, **{k: body[k] for k in ECHO})
    # Keep exact accepted outcomes through validity; keep the IDs against reuse.
    requests = {
        k: (
            v
            if "reply" in v and datetime.fromisoformat(v["body"]["expires_at"]) > now
            else {"installation": None}
        )
        for k, v in ledger.requests.items()
    }
    requests[request] = {"installation": installation, "body": body, "reply": result}
    committed = replace(updated or state, delivery=replace(projected, requests=requests))
    return committed, (200, deepcopy(result))


@dataclass(frozen=True)
class Command:
    path: str
    installation: str
    body: Doc
    deadline: float
    result: Future[Reply] = field(default_factory=Future)


class Inbox:
    """Two bounded socket waiters. Only the alarm-loop thread claims work."""

    def __init__(self) -> None:
        self.ready = Event()
        self._lock = Lock()
        self._queue: deque[Command] = deque()
        self.snapshot: tuple[Ledger, datetime] | None = None

    def handle(self, path: str, installation: str, body: Doc | None, now: datetime) -> Reply:
        if not re.fullmatch(r"inst-[0-9a-f]{32}", installation):
            return rejected()
        if path == "/v1/wake" and body is None:
            snapshot = self.snapshot
            if snapshot:
                pull = snapshot[0].pull(installation, snapshot[1], now)
                if pull is not None:
                    return 200, pull
            return 503, {"version": 1, "error": "unavailable"}
        if path not in ("/v1/wake/actions", "/v1/wake/registration") or body is None:
            return rejected()
        if (
            type(body.get("version")) is not int
            or body["version"] != 1
            or type(body.get("revision")) is not int
            or (path.endswith("actions") and type(body.get("confirmed")) is not bool)
        ):
            return rejected()
        command = Command(path, installation, deepcopy(body), monotonic() + 1.5)
        with self._lock:
            if len(self._queue) >= 2:
                return unavailable()
            self._queue.append(command)
            self.ready.set()
        try:
            return command.result.result(timeout=max(0, command.deadline - monotonic()))
        except TimeoutError:
            command.result.cancel()
            return unavailable()

    def drain(self, execute: Callable[[Command], Reply]) -> None:
        with self._lock:
            commands, self._queue = self._queue, deque()
            self.ready.clear()
        for command in commands:
            if not command.result.set_running_or_notify_cancel():
                continue
            try:
                reply = execute(command) if monotonic() < command.deadline else unavailable()
            except Exception:  # noqa: BLE001 — isolate socket failures from desktop alarms.
                reply = unavailable()
            command.result.set_result(reply)
