"""Pure safety rules for automatic catch-up watering.

Nothing here talks to Home Assistant or Rachio, so every rule can be tested
with plain data. A rule answers one question: may this skipped schedule be
started automatically right now? Anything missing, stale or ambiguous says no.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WATERING_EVENT_TYPES = frozenset({"SCHEDULE_STATUS", "ZONE_STATUS"})
MIN_WAIT_AFTER_SKIP = timedelta(minutes=120)


def rule_zone_ids(rule: dict[str, object]) -> frozenset[str]:
    """Return the Rachio zone ids a schedule rule waters."""
    zones = rule.get("zones")
    if not isinstance(zones, list):
        return frozenset()
    return frozenset(
        str(zone["zoneId"]) for zone in zones if isinstance(zone, dict) and zone.get("zoneId")
    )


def is_watering_event(event: dict[str, object]) -> bool:
    """Return whether a schedule or zone status event is about watering.

    Every such event counts, whatever its subtype, except a skip.
    """
    return event.get("type") in WATERING_EVENT_TYPES and "SKIP" not in str(
        event.get("subType", "")
    ).upper()


def watering_since_skip(
    events: list[dict[str, object]],
    *,
    skip_event_ms: int,
    rule_id: str,
    own_zone_ids: frozenset[str],
    rule_zone_map: dict[str, frozenset[str]],
) -> str | None:
    """Say whether watering followed the skip: "ran", "unclear" or None.

    "ran": an event names this schedule or one of its zones, or a schedule that
    shares them or is unknown. "unclear": an event names neither a zone nor a
    schedule, so it cannot be placed. Events clearly about other zones are ignored.
    """
    unclear = False
    for event in events:
        if not is_watering_event(event) or int(event["eventDate"]) <= skip_event_ms:
            continue
        schedule_id = event.get("scheduleId")
        zone_id = event.get("zoneId")
        if schedule_id and str(schedule_id) == rule_id:
            return "ran"
        if zone_id:
            if str(zone_id) in own_zone_ids:
                return "ran"
            continue  # a zone event for a zone this schedule does not use
        if schedule_id:
            other_zones = rule_zone_map.get(str(schedule_id))
            if other_zones is None or not other_zones.isdisjoint(own_zone_ids):
                return "ran"
            continue  # another schedule on other zones
        unclear = True  # no ids at all: cannot be ruled out
    return "unclear" if unclear else None


def timing_block_reason(
    skip_at_text: object, current: datetime, safe_window_end_hour: int
) -> str | None:
    """Return why the skip may not be answered now: same day, old enough, inside the window."""
    try:
        skip_at = datetime.fromisoformat(str(skip_at_text))
    except ValueError:
        return "skip_time_unknown"
    if skip_at.tzinfo is None or current.tzinfo is None:
        return "skip_time_unknown"
    if skip_at.astimezone(current.tzinfo).date() != current.date():
        return "skip_not_today"
    if current - skip_at < MIN_WAIT_AFTER_SKIP:
        return "waiting_after_skip"
    if current.hour >= safe_window_end_hour:
        return "outside_safe_window"
    return None


LOCKOUT_RETENTION = timedelta(days=8)
START_GUARD_MARGIN = timedelta(minutes=2)
STARTED_RECORD_STATUSES = frozenset({"starting", "executed", "failed"})


def date_unreadable_start_records(
    lockouts: dict[str, dict[str, object]], current: datetime
) -> None:
    """Give a start record with a wrong date a date it can lapse from.

    A date that cannot be read, or one that lies ahead of the clock (the clock
    jumped), would hold every start back for ever. The record is dated now and
    marked, so it holds starts only for its runtime plus the margin.
    """
    for value in lockouts.values():
        if value.get("status") not in STARTED_RECORD_STATUSES:
            continue
        try:
            started = datetime.fromisoformat(str(value.get("started_at") or value.get("decision_at")))
            usable = started.tzinfo is not None and started <= current + START_GUARD_MARGIN
        except (ValueError, TypeError):
            usable = False
        if usable:
            continue
        try:
            minutes = int(value.get("runtime_minutes", MAX_RUNTIME_MINUTES))
        except (ValueError, TypeError):
            minutes = MAX_RUNTIME_MINUTES
        value["started_at"] = current.isoformat()
        value["runtime_minutes"] = max(0, min(minutes, MAX_RUNTIME_MINUTES))
        value["date_unreadable"] = True


def recent_start_block_reason(
    lockouts: dict[str, dict[str, object]], current: datetime
) -> str | None:
    """Return a reason while an earlier start may still be running.

    Any start we made, a failed one included (its answer may have been lost),
    holds back every other start until its runtime plus a margin has passed.
    """
    date_unreadable_start_records(lockouts, current)
    reason = None
    for value in lockouts.values():
        if value.get("status") not in STARTED_RECORD_STATUSES:
            continue
        started = datetime.fromisoformat(str(value.get("started_at") or value.get("decision_at")))
        minutes = int(value.get("runtime_minutes", MAX_RUNTIME_MINUTES))
        if current < started + timedelta(minutes=minutes) + START_GUARD_MARGIN:
            if not value.get("date_unreadable"):
                return "recent_start"
            reason = "start_record_unreadable"
    return reason


def own_start_today(
    lockouts: dict[str, dict[str, object]], rule_id: str, current: datetime
) -> bool:
    """Return whether we already started this schedule today (controller's day).

    A second skip record for the same schedule on the same day does not earn
    a second start.
    """
    for value in lockouts.values():
        if value.get("rule_id") != rule_id or value.get("status") not in STARTED_RECORD_STATUSES:
            continue
        try:
            started = datetime.fromisoformat(str(value.get("started_at") or value.get("decision_at")))
        except ValueError:
            return True
        if current.tzinfo is not None and started.tzinfo is not None:
            if started.astimezone(current.tzinfo).date() == current.date():
                return True
    return False


def history_block_reason(skip_at_text: object, history_since: datetime | None) -> str | None:
    """Without a readable lockout history, only skips logged after start-up may start.

    A lockout store that is missing, corrupt or unreadable cannot say which
    skips were already answered, so older skips are left alone.
    """
    if history_since is None:
        return None
    try:
        skip_at = datetime.fromisoformat(str(skip_at_text))
    except ValueError:
        return "skip_time_unknown"
    if skip_at.tzinfo is None or history_since.tzinfo is None or skip_at < history_since:
        return "skip_before_history"
    return None


def prune_lockouts(
    lockouts: dict[str, dict[str, object]], current: datetime
) -> dict[str, dict[str, object]]:
    """Drop lockouts older than the retention period; keep any that cannot be dated."""
    kept: dict[str, dict[str, object]] = {}
    for key, value in lockouts.items():
        try:
            at = datetime.fromisoformat(str(value.get("decision_at")))
            old = at.tzinfo is not None and current.tzinfo is not None and current - at > LOCKOUT_RETENTION
        except (ValueError, AttributeError):
            old = False
        if not old:
            kept[key] = value
    return kept


MAX_GAUGE_AGE = timedelta(hours=6)
MM_PER_UNIT = {"mm": 1.0, "millimeter": 1.0, "millimeters": 1.0, "in": 25.4, "inch": 25.4, "inches": 25.4}


@dataclass(frozen=True, slots=True)
class RainContext:
    """What Home Assistant can say about rain right now. The default knows nothing."""

    source_configured: bool = False
    gauge_mm: float | None = None
    forecast_today_mm: float | None = None
    forecast_undated: bool = False
    gauge_age: timedelta | None = None
    gauge_age_required: bool = False


def gauge_mm(value: object, unit: object, status: object) -> float | None:
    """Return a usable rain gauge total in millimetres, or None."""
    if status != "ok":
        return None
    try:
        amount = float(str(value))
    except ValueError:
        return None
    factor = MM_PER_UNIT.get(str(unit or "mm").strip().lower())
    if factor is None or amount < 0:
        return None
    return amount * factor


def forecast_today_mm(outlook: dict[str, object] | None) -> float | None:
    """Return today's forecast rain in mm; None when the forecast is unavailable or unusable."""
    if not isinstance(outlook, dict) or outlook.get("status") != "forecast_available":
        return None
    if outlook.get("days_dated") is not True:
        return None  # without dates the first item cannot be called today
    for item in outlook.get("forecast") or []:
        if isinstance(item, dict) and item.get("label") == "today":
            value = item.get("precip_mm")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return float(value)
    return None


def rain_block_reason(
    *,
    observed_mm: float | None,
    predicted_mm: float | None,
    threshold_mm: float | None,
    rain: RainContext,
) -> str | None:
    """Return why rain (seen or expected) means no automatic start, else None.

    Rain seen is the larger of the skip's figure and the gauge. Rain expected is
    today's forecast when it is usable, else the prediction written in the skip
    summary. Missing figures never count as "no rain".
    """
    if observed_mm is None or threshold_mm is None:
        return "rain_unknown"
    if not rain.source_configured:
        return "no_rain_source"
    if rain.gauge_mm is None:
        return "rain_gauge_unavailable"
    if rain.gauge_age is None:
        if rain.gauge_age_required:
            return "rain_gauge_stale"  # a source that must date its reading gave no time
    elif not timedelta(0) <= rain.gauge_age <= MAX_GAUGE_AGE:
        return "rain_gauge_stale"
    seen = max(observed_mm, rain.gauge_mm)
    if rain.forecast_undated:
        return "rain_forecast_undated"
    if rain.forecast_today_mm is not None:
        total = max(seen, rain.forecast_today_mm)
    elif predicted_mm is None:
        return "rain_forecast_unknown"
    else:
        total = seen + predicted_mm
    return "rain_satisfied" if total >= threshold_mm else None


MAX_EVIDENCE_AGE = timedelta(minutes=30)


@dataclass(frozen=True, slots=True)
class EvidenceContext:
    """How much the controller evidence can be trusted right now. The default trusts nothing."""

    age: timedelta | None = None
    health: str = "unknown"
    signals: tuple[str, ...] = ()
    time_zone: str | None = None


def controller_now(current: datetime, time_zone: str | None) -> datetime | None:
    """Return `current` on the controller's own clock, or None when its zone is unknown.

    Rachio writes the time zone as an IANA name. Home Assistant may run in
    another zone, so the day and the window are judged on the controller's clock.
    """
    if not time_zone:
        return None
    try:
        return current.astimezone(ZoneInfo(str(time_zone)))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def evidence_block_reason(evidence: EvidenceContext) -> str | None:
    """Return why the evidence is too old, unhealthy or unclear to start watering."""
    if evidence.age is None or evidence.age < timedelta(0) or evidence.age > MAX_EVIDENCE_AGE:
        return "evidence_stale"
    if evidence.health != "healthy":
        return "evidence_unhealthy"
    if any(signal not in {"on", "off"} for signal in evidence.signals):
        return "controller_signal_unknown"
    if controller_now(datetime.fromtimestamp(0).astimezone(), evidence.time_zone) is None:
        return "controller_time_zone_unknown"
    return None


MAX_RUNTIME_MINUTES = 60
UNUSABLE_STATES = frozenset({"unavailable", "unknown", "", "none"})


def start_block_reason(
    *,
    target_state: object,
    zone_states: dict[str, object],
    upcoming_runs: list[dict[str, object]],
    current: datetime,
    runtime_minutes: int,
) -> str | None:
    """Return why a start right now could disturb or fail to reach the garden.

    Starting a zone stops whatever is watering, so refuse while any zone is on
    or while a scheduled run is in progress or begins within the runtime. A
    soak pause shows no zone on, so the upcoming runs are checked as well.
    An unreadable zone is never taken to be off.
    """
    if str(target_state).lower() in UNUSABLE_STATES:
        return "zone_unavailable"
    if not zone_states:
        return "zones_unknown"
    for state in zone_states.values():
        if str(state).lower() in UNUSABLE_STATES:
            return "zone_state_unknown"
        if state == "on":
            return "watering_in_progress"
    finish = current + timedelta(minutes=runtime_minutes)
    for run in upcoming_runs:
        try:
            start = datetime.fromisoformat(str(run["start"]))
            end = datetime.fromisoformat(str(run["end"]))
        except (KeyError, ValueError):
            return "upcoming_runs_unknown"
        if start <= finish and end > current:
            return "run_due_soon"
    return None
