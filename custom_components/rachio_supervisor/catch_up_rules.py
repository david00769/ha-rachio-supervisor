"""Pure safety rules for automatic catch-up watering.

Nothing here talks to Home Assistant or Rachio, so every rule can be tested
with plain data. A rule answers one question: may this skipped schedule be
started automatically right now? Anything missing, stale or ambiguous says no.
"""

from __future__ import annotations

from datetime import datetime, timedelta

WATERING_EVENT_TYPES = frozenset({"SCHEDULE_STATUS", "ZONE_STATUS"})
WATERING_EVENT_SUFFIXES = ("STARTED", "COMPLETED", "STOPPED")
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
    """Return whether a Rachio event says water started, finished or was stopped."""
    return event.get("type") in WATERING_EVENT_TYPES and str(
        event.get("subType", "")
    ).endswith(WATERING_EVENT_SUFFIXES)


def watering_since_skip(
    events: list[dict[str, object]],
    *,
    skip_event_ms: int,
    rule_id: str,
    own_zone_ids: frozenset[str],
    rule_zone_map: dict[str, frozenset[str]],
) -> bool:
    """Return whether anything may have watered this schedule's zones after the skip.

    Only an event that is clearly about another zone is ignored. A quick run, a
    manual run or another schedule may carry no usable zone id, and then it counts.
    """
    for event in events:
        if not is_watering_event(event) or int(event["eventDate"]) <= skip_event_ms:
            continue
        schedule_id = event.get("scheduleId")
        zone_id = event.get("zoneId")
        if schedule_id and str(schedule_id) == rule_id:
            return True
        if zone_id:
            if str(zone_id) in own_zone_ids:
                return True
            continue  # a zone event for a zone this schedule does not use
        if schedule_id:
            other_zones = rule_zone_map.get(str(schedule_id))
            if other_zones is None or not other_zones.isdisjoint(own_zone_ids):
                return True
            continue  # another schedule on other zones
        return True  # no ids at all: cannot be ruled out
    return False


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
