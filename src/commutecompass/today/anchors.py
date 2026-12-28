"""Read-only checklist timing. The consumer owns the items and their state."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .companion_evidence import BINDING, CompanionEvidence, bind, validity
from .evidence import as_utc

_NEW_YORK = ZoneInfo("America/New_York")


def anchor(
    request: dict[str, object], evidence: CompanionEvidence, now: datetime,
) -> dict[str, object]:
    unknown: dict[str, object] = {"status": "unknown"}
    if set(request) != BINDING | {"kind"}:
        return unknown
    try:
        item = bind(request, evidence, now)
        kind = request["kind"]
        at: datetime | None
        if kind == "evening_before":
            hour = evidence.evening_hour
            if evidence.source != "outlook" or type(hour) is not int or not 17 <= hour <= 23:
                return unknown
            previous = item.start_at.astimezone(_NEW_YORK).date() - timedelta(days=1)
            at = as_utc(datetime.combine(previous, time(hour), _NEW_YORK))
        elif kind == "prep":
            at = item.prep_at
        elif kind == "leave" and item.mode == "in_person":
            at = item.leave_at
        else:
            return unknown
        if at is None or as_utc(now) >= item.end_at:
            return unknown
        timing_covers = evidence.timing_covers or evidence.covers
        if not timing_covers(max(as_utc(now), at), item.end_at):
            return unknown
        return {
            "status": "ok", **validity(evidence), "kind": kind,
            "occurrence_id": item.occurrence_id,
            "start_at": request["start_at"], "end_at": request["end_at"],
            "anchor_at": at.isoformat().replace("+00:00", "Z"),
        }
    except (ValueError, OverflowError):
        return unknown
