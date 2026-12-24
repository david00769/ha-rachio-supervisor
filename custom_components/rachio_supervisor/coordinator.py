"""Coordinator scaffold for Rachio Supervisor."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from functools import partial
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .reporting import normalize_upcoming_runs, positive_seconds, retain_last_good_runs

from .const import (
    CONF_ALLOW_MOISTURE_WRITE_BACK,
    CONF_AUTO_CATCH_UP_SCHEDULES,
    CONF_AUTO_MOISTURE_WRITE_SCHEDULES,
    CONF_AUTO_MISSED_RUN_SCHEDULES,
    CONF_CLOUDHOOK_URL,
    CONF_ENABLE_PERSISTENT_NOTIFICATIONS,
    CONF_HEALTH_RECONCILE_HOUR,
    CONF_HEALTH_RECONCILE_MINUTE,
    CONF_IMPORT_RACHIO_ZONE_PHOTOS,
    CONF_MOISTURE_SENSOR_ENTITIES,
    CONF_OBSERVE_FIRST,
    CONF_RACHIO_FORECAST_UNITS,
    DEFAULT_RACHIO_FORECAST_UNITS,
    FORECAST_UNITS_AUTO,
    FORECAST_UNITS_METRIC,
    FORECAST_UNITS_US,
    CONF_RACHIO_CONFIG_ENTRY_ID,
    CONF_RAIN_ACTUALS_ENTITY,
    CONF_RAIN_SOURCE_MODE,
    CONF_SAFE_WINDOW_END_HOUR,
    CONF_SCHEDULE_MOISTURE_MAP,
    CONF_SITE_NAME,
    CONF_WEATHER_UNDERGROUND_API_KEY,
    CONF_WEATHER_UNDERGROUND_STATION_ID,
    CONF_WEBHOOK_ID,
    CONF_ZONE_COUNT,
    DEFAULT_ENABLE_PERSISTENT_NOTIFICATIONS,
    DEFAULT_HEALTH_RECONCILE_HOUR,
    DEFAULT_HEALTH_RECONCILE_MINUTE,
    DEFAULT_IMPORT_RACHIO_ZONE_PHOTOS,
    DEFAULT_RAIN_SOURCE_MODE,
    DEFAULT_SAFE_WINDOW_END_HOUR,
    DOMAIN,
    RAIN_SOURCE_MODE_ENTITY,
    RAIN_SOURCE_MODE_NONE,
    RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
)
from .catch_up_rules import (
    history_block_reason,
    EvidenceContext,
    controller_now,
    MAX_RUNTIME_MINUTES,
    RainContext,
    evidence_block_reason,
    forecast_today_mm,
    gauge_mm,
    own_start_today,
    prune_lockouts,
    recent_start_block_reason,
    rain_block_reason,
    start_block_reason,
    rule_zone_ids,
    timing_block_reason,
    watering_since_skip,
)
from .discovery import (
    LinkedRachioEntities,
    ScheduleEntityRef,
    ZoneEntityRef,
    discover_linked_entities,
)
from .photo_import import imported_zone_photo_paths, import_rachio_zone_photo
from .rachio_api import RachioClient, RachioClientError

EVENT_LOOKBACK_HOURS = 168
EXPECTED_EVENT_FRESHNESS_HOURS = 36
DEGRADED_FAST_WINDOW_HOURS = 2
AUTO_MOISTURE_WRITE_COOLDOWN_HOURS = 24
ZONE_PLACEHOLDER_PATH = "/rachio_supervisor/zone-placeholder.svg"
WEATHER_UNDERGROUND_CURRENT_URL = "https://api.weather.com/v2/pws/observations/current"
WORD_RE = re.compile(r"[a-z0-9]+")
WEATHER_UNDERGROUND_STATION_RE = re.compile(r"^[A-Z0-9_-]{3,32}$")
MOISTURE_FRESH_HOURS = 6
MOISTURE_RECENT_HOURS = 30
MOISTURE_STALE_HOURS = 72
MOISTURE_COMPANION_SUFFIXES = (
    "soil_sampling",
    "battery",
    "linkquality",
    "soil_calibration",
    "soil_warning",
)

RAIN_MM_RE = re.compile(r"observed ([0-9.]+) mm(?: and predicted ([0-9.]+) mm)?")
THRESHOLD_MM_RE = re.compile(r"threshold of ([0-9.]+) mm")
FLOW_ALERT_RE = re.compile(r"\b(?P<kind>low|high)[ -]?flow\b", re.IGNORECASE)
FLOW_BASELINE_RE = re.compile(
    r"baseline flow rate for (?P<zone>.+?) is now set at (?P<flow>[0-9.]+)\s*lpm",
    re.IGNORECASE,
)
FLOW_ALERT_ZONE_RE = re.compile(
    r"(?:low|high)[ -]?flow(?:[^A-Za-z0-9]+(?:in|for|on))? (?P<zone>.+?)(?: at |\.|$)",
    re.IGNORECASE,
)
FLOW_STABLE_TOLERANCE_RATIO = 0.15
DRY_THRESHOLD = 25.0
WET_THRESHOLD = 60.0
RAIN_HINT_WORDS = ("rain", "rainfall", "precip", "precipitation")
WEATHER_PROBE_HINT_WORDS = (
    "weather",
    "station",
    "source",
    "provider",
    "pws",
    "rain",
    "precip",
    "temp",
    "humidity",
)
WEBHOOK_REPAIR_ISSUE_PREFIX = "webhook_registration_"
RAIN_SOURCE_DOMAINS = {"sensor", "weather"}
INVALID_RAIN_CANDIDATE_STATUSES = {"missing", "non_numeric"}
SUPERVISOR_RAIN_DIAGNOSTIC_SUFFIXES = (
    "actual_rain_24h",
    "observed_rain_24h",
    "rain_actuals_source",
    "catch_up_evidence",
    "last_catch_up_decision",
)
RAIN_TOTAL_ATTRIBUTE_ALIASES = {
    "rain24h": ("rain_24h", "24h", "high"),
    "rainlast24h": ("rain_last_24h", "24h", "high"),
    "precipitation24h": ("precipitation_24h", "24h", "high"),
    "preciptotal24h": ("precipTotal24h", "24h", "high"),
    "observedprecipitation24h": ("observed_precipitation_24h", "24h", "high"),
    "raintoday": ("rain_today", "today", "medium"),
    "dailyrain": ("daily_rain", "today", "medium"),
    "precipitationtoday": ("precipitation_today", "today", "medium"),
    "preciptoday": ("precip_today", "today", "medium"),
    "preciptotal": ("precipTotal", "today", "medium"),
    "observedprecipitation": ("observed_precipitation", "observed_total", "medium"),
    "observedrain": ("observed_rain", "observed_total", "medium"),
    "rain": ("rain", "observed_total", "medium"),
    "precipitation": ("precipitation", "observed_total", "medium"),
    "rainsince9am": ("rain_since_9am", "since_9am", "medium"),
    "rainfall9am": ("rainfall_9am", "since_9am", "medium"),
    "rainlasthour": ("rain_last_hour", "last_hour", "low"),
}
RAIN_RATE_ATTRIBUTE_ALIASES = {
    "rainrate",
    "preciprate",
    "precipitationrate",
}


@dataclass(frozen=True, slots=True)
class RainActualsResolution:
    """Resolved observed-rain source details."""

    value: str
    unit: str | None
    status: str
    missing_input: str | None
    reason: str | None
    window: str
    confidence: str
    source_type: str = "home_assistant_entity"
    source_id: str | None = None
    observed_at: str | None = None
    observed_at_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class MoistureEvidenceSnapshot:
    """Resolved dated evidence from one mapped Home Assistant moisture sensor."""

    source_entity_id: str | None
    observed_value: str | None
    observed_at: str | None
    source_state: str | None
    source_last_updated: str | None
    source_age_label: str
    sampling_interval_seconds: int | None
    freshness: str
    confidence: str
    age_label: str
    quality_flags: tuple[str, ...]
    quality_note: str | None
    boundary_suspicious: bool = False


@dataclass(slots=True)
class MoistureEvidenceCacheEntry:
    """Runtime cache for the last useful numeric moisture observation."""

    observed_value: str
    observed_at: str
    boundary_value: str | None = None
    boundary_count: int = 0


@dataclass(slots=True)
class ScheduleSnapshot:
    """Schedule-level status snapshot."""

    rule_id: str
    name: str
    status: str
    reason: str
    catch_up_candidate: str
    policy_mode: str
    policy_basis: str
    schedule_entity_id: str | None
    zone_entity_id: str | None
    controller_zone_id: str | None
    moisture_entity_id: str | None
    moisture_value: str | None
    moisture_band: str
    moisture_status: str
    moisture_write_back_ready: str
    recommended_action: str
    review_state: str
    runtime_minutes: int
    last_run_at: str | None
    last_skip_at: str | None
    summary: str
    threshold_mm: float | None
    observed_mm: float | None
    skip_event_id: str | None = None
    skip_event_ms: int | None = None
    runtime_known: bool = True
    zone_count: int = 1
    auto_block_reason: str | None = None
    predicted_mm: float | None = None
    not_needed_reason: str = "rain_satisfied"
    moisture_last_updated: str | None = None
    rachio_moisture_value: str | None = None
    write_value: str | None = None
    write_summary: str = "No moisture write target."
    auto_moisture_write_enabled: bool = False
    auto_moisture_write_status: str = "off"
    last_moisture_write_status: str | None = None
    imported_image_path: str | None = None
    rachio_image_available: bool = False
    photo_import_status: str = "disabled"
    photo_import_reason: str | None = None
    moisture_observed_value: str | None = None
    moisture_observed_at: str | None = None
    moisture_age_label: str = "unknown"
    moisture_freshness: str = "expired"
    moisture_confidence: str = "none"
    moisture_quality_note: str | None = None
    moisture_quality_flags: tuple[str, ...] = ()
    moisture_source_state: str | None = None
    moisture_source_last_updated: str | None = None
    moisture_source_age_label: str = "unknown"
    moisture_sampling_interval_seconds: int | None = None
    next_run_at: str | None = None
    watering_days: tuple[str, ...] = ()


@dataclass(slots=True)
class RachioEvidenceSnapshot:
    """Controller evidence returned from the public Rachio API."""

    controller_name: str
    controller_id: str
    last_event_summary: str
    last_event_at: str | None
    last_run_summary: str
    last_run_at: str | None
    last_skip_summary: str
    last_skip_at: str | None
    observed_rain_24h: str
    observed_rain_status: str
    observed_rain_best_event: dict[str, object] | None
    webhook_count: int
    webhook_health: str
    webhook_url: str | None
    webhook_external_id: str | None
    flow_alert_snapshots: tuple["FlowAlertSnapshot", ...]
    schedule_snapshots: tuple[ScheduleSnapshot, ...]
    weather_source_probe: dict[str, object] | None = None
    weather_outlook: dict[str, object] | None = None
    physical_zones: tuple[dict[str, object], ...] = ()
    upcoming_runs: tuple[dict[str, object], ...] = ()
    upcoming_runs_status: str = "unavailable"
    upcoming_runs_updated_at: str | None = None
    captured_at: str | None = None
    controller_time_zone: str | None = None
    rule_zone_ids: dict[str, frozenset[str]] = field(default_factory=dict)


@dataclass(slots=True)
class FlowAlertSnapshot:
    """Flow-alert review status derived from Rachio event history."""

    rule_id: str
    zone_name: str
    alert_kind: str
    alert_at: str
    alert_summary: str
    status: str
    reason: str
    recommended_action: str
    baseline_before_lpm: float | None
    baseline_after_lpm: float | None
    baseline_delta_percent: float | None
    calibration_at: str | None
    review_state: str
    summary: str
    native_clear_status: str = "not_supported_by_public_api"
    native_clear_note: str = (
        "Rachio's documented public API does not expose an endpoint to dismiss native app alerts."
    )


@dataclass(slots=True)
class SupervisorSnapshot:
    """Site-level public snapshot for the first runtime milestone."""

    health: str
    supervisor_mode: str
    supervisor_reason: str
    data_completeness: str
    missing_inputs: tuple[str, ...]
    runtime_integrity: str
    mode: str
    action_posture: str
    site_name: str
    linked_entry_title: str
    linked_entry_state: str
    rachio_config_entry_id: str
    rain_actuals_entity: str
    zone_count: int
    configured_zone_count: int
    active_zone_count: int
    active_schedule_count: int
    connectivity: str
    rain_state: str
    rain_delay_state: str
    standby_state: str
    actual_rain_value: str
    actual_rain_unit: str | None
    rain_actuals_status: str
    rain_actuals_reason: str
    rain_actuals_window: str
    rain_actuals_confidence: str
    controller_name: str
    controller_id: str
    last_event_summary: str
    last_event_at: str | None
    last_run_summary: str
    last_run_at: str | None
    last_skip_summary: str
    last_skip_at: str | None
    observed_rain_24h: str
    observed_rain_status: str
    observed_rain_best_event: dict[str, object] | None
    webhook_count: int
    webhook_health: str
    webhook_url: str | None
    webhook_external_id: str | None
    ready_moisture_write_count: int
    moisture_write_queue: str
    recommended_moisture_write_count: int
    recommended_moisture_write_queue: str
    active_recommendation_count: int
    active_recommendation_queue: str
    acknowledged_recommendation_count: int
    acknowledged_recommendation_queue: str
    catch_up_evidence_status: str
    catch_up_evidence_reason: str
    catch_up_schedule_name: str | None
    catch_up_runtime_minutes: int
    catch_up_summary: str
    catch_up_decision_at: str | None
    catch_up_evidence_label: str
    catch_up_action_label: str
    last_catch_up_decision: str
    active_flow_alert_count: int
    flow_alert_queue: str
    last_flow_alert_decision: str
    last_reconciliation: str | None
    last_moisture_write_status: str
    last_moisture_write_at: str | None
    last_moisture_write_schedule: str | None
    last_moisture_write_value: str | None
    last_refresh: str
    notes: tuple[str, ...]
    moisture_review_items: tuple[dict[str, object], ...]
    zone_overview_items: tuple[dict[str, object], ...]
    rain_source_candidates: tuple[dict[str, object], ...]
    rachio_weather_probe: dict[str, object] | None
    weather_outlook: dict[str, object] | None
    discovered_entities: dict[str, object]
    schedule_snapshots: tuple[ScheduleSnapshot, ...]
    upcoming_runs: tuple[dict[str, object], ...] = ()
    upcoming_runs_status: str = "unavailable"
    upcoming_runs_updated_at: str | None = None
    rain_source_mode: str = DEFAULT_RAIN_SOURCE_MODE
    rain_source_label: str = "unconfigured"
    rain_source_observed_at: str | None = None


def webhook_repair_issue_id(entry_id: str) -> str:
    """Return the stable Home Assistant repair issue id for one entry."""
    return f"{WEBHOOK_REPAIR_ISSUE_PREFIX}{entry_id}"


def event_dt(event: dict[str, object]) -> datetime:
    """Return the event timestamp in local time."""
    return dt_util.as_local(
        datetime.fromtimestamp(int(event["eventDate"]) / 1000, tz=timezone.utc)
    )


def summarize_event(event: dict[str, object] | None) -> str:
    """Summarize a Rachio event for display."""
    if not event:
        return "none"
    summary = str(event.get("summary", "")).strip()
    if summary:
        return summary
    subtype = str(event.get("subType", "")).strip()
    event_type = str(event.get("type", "")).strip()
    return f"{event_type} {subtype}".strip() or "event"


def latest_event_by_schedule(
    events: list[dict[str, object]],
    event_type: str,
    subtypes: tuple[str, ...],
) -> dict[str, dict[str, object]]:
    """Return the latest event for each schedule id."""
    result: dict[str, dict[str, object]] = {}
    for event in events:
        schedule_id = event.get("scheduleId")
        if not schedule_id:
            continue
        if event.get("type") != event_type:
            continue
        subtype = str(event.get("subType", ""))
        if subtypes and subtype not in subtypes:
            continue
        key = str(schedule_id)
        existing = result.get(key)
        if existing is None or int(event["eventDate"]) > int(existing["eventDate"]):
            result[key] = event
    return result


def parse_skip_rain(summary: str) -> tuple[float | None, float | None, float | None]:
    """Parse observed, predicted and threshold rain from a skip summary."""
    observed = predicted = threshold = None
    rain_match = RAIN_MM_RE.search(summary)
    if rain_match:
        observed = float(rain_match.group(1))
        if rain_match.group(2) is not None:
            predicted = float(rain_match.group(2))
    threshold_match = THRESHOLD_MM_RE.search(summary)
    if threshold_match:
        threshold = float(threshold_match.group(1))
    return observed, predicted, threshold


def parse_skip_summary(summary: str) -> tuple[float | None, float | None]:
    """Parse observed and threshold rain from a skip summary."""
    observed, _predicted, threshold = parse_skip_rain(summary)
    return observed, threshold


def observed_rain_24h(
    events: list[dict[str, object]],
    current: datetime,
) -> tuple[str, str, dict[str, object] | None]:
    """Return the best observed rain from Rachio skip events in the last 24h."""
    window_start = current - timedelta(hours=24)
    best_event: dict[str, object] | None = None
    observed_event_count = 0
    latest_skip_event: dict[str, object] | None = None
    for event in events:
        if event.get("type") != "WEATHER_INTELLIGENCE":
            continue
        if "SKIP" not in str(event.get("subType", "")):
            continue
        happened_at = event_dt(event)
        if happened_at < window_start or happened_at > current:
            continue
        if latest_skip_event is None or int(event["eventDate"]) > int(
            latest_skip_event["eventDate"]
        ):
            latest_skip_event = event
        observed_mm, threshold_mm = parse_skip_summary(str(event.get("summary", "")))
        if observed_mm is None:
            continue
        observed_event_count += 1
        candidate = {
            "event_id": event.get("id"),
            "schedule_id": event.get("scheduleId"),
            "happened_at": happened_at.isoformat(),
            "observed_mm": observed_mm,
            "threshold_mm": threshold_mm,
            "summary": event.get("summary"),
            "window_start": window_start.isoformat(),
            "window_end": current.isoformat(),
            "observed_event_count": observed_event_count,
            "latest_skip_event_id": latest_skip_event.get("id")
            if latest_skip_event
            else None,
            "latest_skip_happened_at": event_dt(latest_skip_event).isoformat()
            if latest_skip_event
            else None,
            "latest_skip_summary": latest_skip_event.get("summary")
            if latest_skip_event
            else None,
        }
        if best_event is None or float(candidate["observed_mm"]) > float(
            best_event["observed_mm"]
        ):
            best_event = candidate
    if best_event is None:
        fallback = {
            "window_start": window_start.isoformat(),
            "window_end": current.isoformat(),
            "observed_event_count": observed_event_count,
            "latest_skip_event_id": latest_skip_event.get("id")
            if latest_skip_event
            else None,
            "latest_skip_happened_at": event_dt(latest_skip_event).isoformat()
            if latest_skip_event
            else None,
            "latest_skip_summary": latest_skip_event.get("summary")
            if latest_skip_event
            else None,
        }
        return "unknown", "not_reported", fallback
    return f"{float(best_event['observed_mm']):.2f}", "observed", best_event


def format_event_state(event: dict[str, object] | None) -> str:
    """Return a compact event state string for operator surfaces."""
    if not event:
        return "none"
    event_time = event_dt(event)
    return (
        f"{event_time:%Y-%m-%d %H:%M}|{event.get('type','')}|"
        f"{event.get('subType','')}|{event.get('summary','')}"
    )[:255]


def normalize_words(value: str) -> set[str]:
    """Normalize a string into lowercase word tokens."""
    return set(WORD_RE.findall(value.lower()))


def flow_alert_kind(summary: str) -> str | None:
    """Return low_flow/high_flow when an event summary describes a flow alert."""
    match = FLOW_ALERT_RE.search(summary)
    if not match:
        return None
    return f"{match.group('kind').lower()}_flow"


def flow_alert_zone_name(summary: str) -> str | None:
    """Parse a best-effort zone label from a flow-alert summary."""
    match = FLOW_ALERT_ZONE_RE.search(summary)
    if not match:
        return None
    zone_name = match.group("zone").strip(" .")
    return zone_name or None


def baseline_event(event: dict[str, object]) -> tuple[str, float] | None:
    """Parse a native Rachio flow-calibration baseline event."""
    match = FLOW_BASELINE_RE.search(str(event.get("summary", "")))
    if not match:
        return None
    return match.group("zone").strip(), float(match.group("flow"))


def event_matches_zone(event: dict[str, object], zone_name: str) -> bool:
    """Return whether event text appears to reference a zone by word overlap."""
    summary_words = normalize_words(str(event.get("summary", "")))
    zone_words = normalize_words(zone_name)
    if not summary_words or not zone_words:
        return False
    return len(summary_words & zone_words) >= min(2, len(zone_words))


def baseline_matches_zone(event: dict[str, object], zone_name: str) -> bool:
    """Return whether a parsed baseline event appears to belong to a zone."""
    parsed = baseline_event(event)
    if parsed is None:
        return False
    parsed_zone, _parsed_flow = parsed
    return event_matches_zone({"summary": parsed_zone}, zone_name)


def build_flow_alert_snapshots(
    events: list[dict[str, object]],
    controller: dict[str, object],
    acknowledged_flow_alert_ids: set[str],
) -> tuple[FlowAlertSnapshot, ...]:
    """Build review state for recent Rachio flow alerts."""
    zones = [
        zone
        for zone in controller.get("zones", [])
        if zone.get("enabled", True) and zone.get("id") and zone.get("name")
    ]
    flow_alerts: list[dict[str, object]] = []
    for event in events:
        summary = str(event.get("summary", ""))
        kind = flow_alert_kind(summary)
        if kind:
            candidate = dict(event)
            candidate["flow_alert_kind"] = kind
            flow_alerts.append(candidate)
    flow_alerts.sort(key=lambda event: int(event["eventDate"]), reverse=True)

    snapshots: list[FlowAlertSnapshot] = []
    seen: set[tuple[str, str]] = set()
    for event in flow_alerts:
        alert_summary = str(event.get("summary", ""))
        kind = str(event["flow_alert_kind"])
        matched_zone = next(
            (zone for zone in zones if event_matches_zone(event, str(zone.get("name", "")))),
            None,
        )
        zone_id = str(matched_zone.get("id")) if matched_zone else "unknown"
        zone_name = (
            str(matched_zone.get("name"))
            if matched_zone
            else flow_alert_zone_name(alert_summary) or "Unknown zone"
        )
        key = (zone_id, kind)
        if key in seen:
            continue
        seen.add(key)

        alert_time = event_dt(event)
        baseline_events = [
            baseline
            for baseline in events
            if baseline_event(baseline) is not None
            and event_dt(baseline) > alert_time
            and baseline_matches_zone(baseline, zone_name)
        ]
        baseline_events.sort(key=lambda baseline: int(baseline["eventDate"]))

        baseline_before = None
        previous_baselines = [
            baseline
            for baseline in events
            if baseline_event(baseline) is not None
            and event_dt(baseline) < alert_time
            and baseline_matches_zone(baseline, zone_name)
        ]
        previous_baselines.sort(key=lambda baseline: int(baseline["eventDate"]), reverse=True)
        if previous_baselines:
            parsed = baseline_event(previous_baselines[0])
            baseline_before = parsed[1] if parsed else None

        baseline_after = None
        calibration_at = None
        if baseline_events:
            parsed = baseline_event(baseline_events[-1])
            if parsed:
                baseline_after = parsed[1]
                calibration_at = event_dt(baseline_events[-1]).isoformat()

        delta_percent = None
        if baseline_before and baseline_after is not None:
            delta_percent = ((baseline_after - baseline_before) / baseline_before) * 100

        rule_id = f"flow|{zone_id}|{kind}|{int(event['eventDate'])}"
        if baseline_after is None:
            status = "calibration_required"
            reason = "A flow alert was seen and no later calibration baseline was found in the inspection window."
            recommended_action = "run_native_calibration"
        elif baseline_before is None:
            status = "calibrated_needs_review"
            reason = "A later calibration exists, but no earlier baseline was available for comparison."
            recommended_action = "review_baseline"
        elif abs((baseline_after - baseline_before) / baseline_before) <= FLOW_STABLE_TOLERANCE_RATIO:
            status = "normal_after_calibration"
            reason = "Post-alert calibration is within the stable-baseline tolerance."
            recommended_action = "clear_review"
        else:
            status = "problem_suspected"
            reason = "Post-alert calibration moved materially from the prior baseline."
            recommended_action = "inspect_zone"

        review_state = (
            "cleared" if rule_id in acknowledged_flow_alert_ids else "pending_review"
        )
        snapshots.append(
            FlowAlertSnapshot(
                rule_id=rule_id,
                zone_name=zone_name,
                alert_kind=kind,
                alert_at=alert_time.isoformat(),
                alert_summary=alert_summary,
                status=status,
                reason=reason,
                recommended_action=recommended_action,
                baseline_before_lpm=baseline_before,
                baseline_after_lpm=baseline_after,
                baseline_delta_percent=delta_percent,
                calibration_at=calibration_at,
                review_state=review_state,
                summary=(
                    f"{zone_name}: {kind.replace('_', ' ')} alert -> {status}"
                    if zone_name != "Unknown zone"
                    else f"{kind.replace('_', ' ')} alert -> {status}"
                ),
            )
        )
    return tuple(snapshots)


def webhook_matches(
    hook: dict[str, object],
    expected_webhook_id: str | None,
    expected_cloudhook_url: str | None,
) -> bool:
    """Return whether a Rachio webhook is this Home Assistant's own webhook.

    Only two things count: the exact cloudhook address, or an address whose
    path ends in this webhook's id. Another Home Assistant's webhook on the
    same cloud host does not match.
    """
    hook_url = str(hook.get("url", ""))
    if expected_cloudhook_url and hook_url == expected_cloudhook_url:
        return True
    if expected_webhook_id:
        path = urllib.parse.urlparse(hook_url).path.rstrip("/")
        return path.endswith(f"/api/webhook/{expected_webhook_id}")
    return False


def stable_id_matches(unique_id: str | None, vendor_id: str) -> bool:
    """Match a complete registry id suffix, never a partial overlapping id."""
    unique_id = (unique_id or "").lower()
    vendor_id = vendor_id.lower()
    return unique_id == vendor_id or any(
        unique_id.endswith(separator + vendor_id) for separator in ("_", "-")
    )


def match_schedule_entity(
    schedule_name: str,
    linked_entities: LinkedRachioEntities,
) -> ScheduleEntityRef | None:
    """Match a Rachio API schedule to a discovered HA schedule entity."""
    schedule_words = normalize_words(schedule_name)
    candidates: list[tuple[int, int, ScheduleEntityRef]] = []
    for entity in linked_entities.schedule_entities:
        entity_words = normalize_words(entity.label)
        overlap = len(schedule_words & entity_words)
        exactish = int(schedule_words == entity_words and bool(schedule_words))
        candidates.append((exactish, overlap, entity))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best = candidates[0]
    if best[0] == 0 and best[1] == 0:
        return None
    return best[2]


def _controller_enabled_zone_map(
    controller: dict[str, object],
) -> dict[str, dict[str, object]]:
    """Return enabled controller zones keyed by Rachio zone id."""
    zones: dict[str, dict[str, object]] = {}
    for zone in controller.get("zones", []):
        if not isinstance(zone, dict):
            continue
        if not zone.get("enabled", True):
            continue
        zone_id = str(zone.get("id", ""))
        if zone_id:
            zones[zone_id] = zone
    return zones


def _extract_rule_zone_ids(value: object) -> tuple[str, ...]:
    """Return Rachio zone ids referenced by a schedule rule payload."""
    zone_ids: list[str] = []

    def _collect(item: object, key_hint: str = "") -> None:
        if isinstance(item, dict):
            for key, nested in item.items():
                normalized = key.replace("_", "").lower()
                if normalized in {"zoneid", "zoneuuid"} and nested:
                    zone_ids.append(str(nested))
                    continue
                if "zone" in normalized:
                    _collect(nested, normalized)
            return
        if isinstance(item, (list, tuple, set)):
            for nested in item:
                _collect(nested, key_hint)
            return
        if key_hint and isinstance(item, str):
            zone_ids.append(item)

    _collect(value)
    deduped: list[str] = []
    for zone_id in zone_ids:
        if zone_id and zone_id not in deduped:
            deduped.append(zone_id)
    return tuple(deduped)


def match_controller_zone_from_rule(
    rule: dict[str, object],
    controller: dict[str, object],
) -> str | None:
    """Resolve a schedule rule to its Rachio controller zone id when unambiguous."""
    enabled_zones = _controller_enabled_zone_map(controller)
    matched_zone_ids = [
        zone_id for zone_id in _extract_rule_zone_ids(rule) if zone_id in enabled_zones
    ]
    if len(matched_zone_ids) == 1:
        return matched_zone_ids[0]
    return None


def match_zone_entity_by_controller_zone(
    controller_zone_id: str | None,
    controller: dict[str, object],
    linked_entities: LinkedRachioEntities,
) -> ZoneEntityRef | None:
    """Match a Rachio controller zone id to its HA zone switch."""
    if not controller_zone_id:
        return None
    needle = controller_zone_id.lower()
    matches = [entity for entity in linked_entities.zone_entities
        if stable_id_matches(entity.unique_id, needle)]
    return matches[0] if len(matches) == 1 else None


def resolve_moisture_entity(
    hass: HomeAssistant,
    mapped_entity_id: str | None,
) -> tuple[str | None, str | None, str, str | None]:
    """Resolve one explicit moisture entity mapping and derive a moisture band."""
    if not mapped_entity_id:
        return None, None, "unmapped", None

    state = hass.states.get(mapped_entity_id)
    if state is None:
        return mapped_entity_id, None, "missing", None
    state_last_updated = getattr(state, "last_updated", None)
    last_updated = state_last_updated.isoformat() if state_last_updated else None
    if state.state in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
        return mapped_entity_id, str(state.state), "unavailable", last_updated
    try:
        numeric = float(state.state)
    except (TypeError, ValueError):
        return mapped_entity_id, str(state.state), "non_numeric", last_updated

    if numeric < DRY_THRESHOLD:
        band = "dry"
    elif numeric > WET_THRESHOLD:
        band = "wet"
    else:
        band = "target"
    return mapped_entity_id, f"{numeric:g}", band, last_updated


def _format_moisture_age(current: datetime, observed_at: str | None) -> str:
    """Return a compact age label for one moisture observation timestamp."""
    if not observed_at:
        return "unknown"
    try:
        observed_dt = datetime.fromisoformat(observed_at)
    except ValueError:
        return "unknown"
    if current.tzinfo is None and observed_dt.tzinfo is not None:
        current = current.replace(tzinfo=observed_dt.tzinfo)
    elif current.tzinfo is not None and observed_dt.tzinfo is None:
        observed_dt = observed_dt.replace(tzinfo=current.tzinfo)
    age = max(timedelta(0), current - observed_dt)
    minutes = int(age.total_seconds() // 60)
    if minutes < 60:
        return f"{max(1, minutes)}m"
    hours = int(age.total_seconds() // 3600)
    if hours < 48:
        return f"{hours}h"
    days = int(age.total_seconds() // 86400)
    return f"{max(1, days)}d"


def _moisture_freshness(current: datetime, observed_at: str | None) -> str:
    """Classify moisture observation age into the public freshness bands."""
    if not observed_at:
        return "expired"
    try:
        observed_dt = datetime.fromisoformat(observed_at)
    except ValueError:
        return "expired"
    if current.tzinfo is None and observed_dt.tzinfo is not None:
        current = current.replace(tzinfo=observed_dt.tzinfo)
    elif current.tzinfo is not None and observed_dt.tzinfo is None:
        observed_dt = observed_dt.replace(tzinfo=current.tzinfo)
    age = current - observed_dt
    if age <= timedelta(hours=MOISTURE_FRESH_HOURS):
        return "fresh"
    if age <= timedelta(hours=MOISTURE_RECENT_HOURS):
        return "recent"
    if age <= timedelta(hours=MOISTURE_STALE_HOURS):
        return "stale"
    return "expired"


def _moisture_band(value: str | None) -> str:
    """Return dry/target/wet for a resolved numeric moisture value."""
    if value is None:
        return "missing"
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "non_numeric"
    if numeric < DRY_THRESHOLD:
        return "dry"
    if numeric > WET_THRESHOLD:
        return "wet"
    return "target"


def _moisture_object_base(entity_id: str) -> str:
    """Return a best-effort object-id base for CS-201Z-style companions."""
    object_id = entity_id.split(".", 1)[-1]
    for suffix in (
        "_soil_moisture",
        "_moisture",
        "_humidity",
        "_temperature",
    ):
        if object_id.endswith(suffix):
            return object_id[: -len(suffix)]
    return object_id


def _find_companion_state(
    hass: HomeAssistant,
    base: str,
    suffix: str,
) -> object | None:
    """Find one likely companion entity by exact id or suffix match."""
    for domain in ("sensor", "number", "select", "binary_sensor"):
        state = hass.states.get(f"{domain}.{base}_{suffix}")
        if state is not None:
            return state
    needle = f"{base}_{suffix}"
    for state in _iter_hass_states(hass):
        entity_id = str(getattr(state, "entity_id", "") or "")
        if entity_id.endswith(needle):
            return state
    return None


def _moisture_companion_info(
    hass: HomeAssistant,
    entity_id: str | None,
    attributes: dict[str, object],
) -> tuple[int | None, tuple[str, ...]]:
    """Return detected sampling interval and available companion suffixes."""
    if not entity_id:
        return None, ()
    base = _moisture_object_base(entity_id)
    companions: list[str] = []
    sampling_interval = _coerce_float(
        attributes.get("soil_sampling")
        or attributes.get("sampling_interval")
        or attributes.get("sampling_interval_seconds")
    )
    for suffix in MOISTURE_COMPANION_SUFFIXES:
        companion = _find_companion_state(hass, base, suffix)
        if companion is None:
            continue
        companions.append(suffix)
        if suffix == "soil_sampling" and sampling_interval is None:
            sampling_interval = _coerce_float(getattr(companion, "state", None))
    if sampling_interval is None:
        return None, tuple(companions)
    return int(sampling_interval), tuple(companions)


def _moisture_quality_note(flags: tuple[str, ...]) -> str | None:
    """Return the most important public quality note for one evidence item."""
    for flag in (
        "missing_sensor",
        "expired_sample",
        "stale_sample",
        "boundary_value_needs_calibration",
        "sensor_sleeping_or_offline",
        "non_numeric_state",
    ):
        if flag in flags:
            return flag
    return None


def _moisture_confidence(
    *,
    freshness: str,
    boundary_suspicious: bool,
    used_cache: bool,
    companion_names: tuple[str, ...],
    flags: tuple[str, ...],
) -> str:
    """Return the public confidence class for one moisture evidence item."""
    if freshness == "expired" or "missing_sensor" in flags:
        return "none"
    if freshness == "stale" or boundary_suspicious:
        return "low"
    if not companion_names:
        return "low"
    if used_cache or freshness == "recent":
        return "medium"
    return "high"


def resolve_moisture_evidence(
    hass: HomeAssistant,
    mapped_entity_id: str | None,
    *,
    cache: dict[str, MoistureEvidenceCacheEntry] | None = None,
    current: datetime | None = None,
) -> MoistureEvidenceSnapshot:
    """Resolve one mapped moisture sensor into dated, cached evidence."""
    current = current or dt_util.now()
    cache = cache if cache is not None else {}
    if not mapped_entity_id:
        return MoistureEvidenceSnapshot(
            source_entity_id=None,
            observed_value=None,
            observed_at=None,
            source_state=None,
            source_last_updated=None,
            source_age_label="unknown",
            sampling_interval_seconds=None,
            freshness="expired",
            confidence="none",
            age_label="unknown",
            quality_flags=(),
            quality_note=None,
        )

    state = hass.states.get(mapped_entity_id)
    cache_entry = cache.get(mapped_entity_id)
    flags: list[str] = []
    used_cache = False
    boundary_suspicious = False
    source_state: str | None = None
    source_last_updated: str | None = None
    attributes: dict[str, object] = {}

    if state is None:
        flags.append("missing_sensor")
        observed_value = cache_entry.observed_value if cache_entry else None
        observed_at = cache_entry.observed_at if cache_entry else None
        used_cache = bool(cache_entry)
    else:
        source_state = str(getattr(state, "state", ""))
        attributes = dict(getattr(state, "attributes", {}) or {})
        state_last_updated = getattr(state, "last_updated", None)
        source_last_updated = (
            state_last_updated.isoformat() if state_last_updated else current.isoformat()
        )
        numeric = None
        if source_state not in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
            numeric = _coerce_float(source_state)
        if numeric is not None:
            observed_value = f"{numeric:g}"
            observed_at = source_last_updated
            boundary_value = observed_value if numeric in {0.0, 100.0} else None
            if boundary_value:
                if (
                    cache_entry
                    and cache_entry.boundary_value == boundary_value
                    and cache_entry.boundary_count > 0
                ):
                    boundary_count = cache_entry.boundary_count + 1
                else:
                    boundary_count = 1
                boundary_suspicious = boundary_count >= 2
                cache[mapped_entity_id] = MoistureEvidenceCacheEntry(
                    observed_value=observed_value,
                    observed_at=observed_at,
                    boundary_value=boundary_value,
                    boundary_count=boundary_count,
                )
            else:
                cache[mapped_entity_id] = MoistureEvidenceCacheEntry(
                    observed_value=observed_value,
                    observed_at=observed_at,
                )
        else:
            if source_state in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
                flags.append("sensor_sleeping_or_offline")
            else:
                flags.append("non_numeric_state")
            observed_value = cache_entry.observed_value if cache_entry else None
            observed_at = cache_entry.observed_at if cache_entry else None
            used_cache = bool(cache_entry)
            boundary_suspicious = bool(
                cache_entry
                and cache_entry.boundary_value in {"0", "100"}
                and cache_entry.boundary_count >= 2
            )

    sampling_interval, companion_names = _moisture_companion_info(
        hass,
        mapped_entity_id,
        attributes,
    )
    freshness = _moisture_freshness(current, observed_at)
    if freshness == "stale":
        flags.append("stale_sample")
    elif freshness == "expired":
        flags.append("expired_sample")
    if boundary_suspicious:
        flags.append("boundary_value_needs_calibration")
    if not companion_names:
        flags.append("missing_companion_health_data")
    quality_flags = tuple(dict.fromkeys(flags))
    return MoistureEvidenceSnapshot(
        source_entity_id=mapped_entity_id,
        observed_value=observed_value,
        observed_at=observed_at,
        source_state=source_state or "missing",
        source_last_updated=source_last_updated,
        source_age_label=_format_moisture_age(current, source_last_updated),
        sampling_interval_seconds=sampling_interval,
        freshness=freshness,
        confidence=_moisture_confidence(
            freshness=freshness,
            boundary_suspicious=boundary_suspicious,
            used_cache=used_cache,
            companion_names=companion_names,
            flags=quality_flags,
        ),
        age_label=_format_moisture_age(current, observed_at),
        quality_flags=quality_flags,
        quality_note=_moisture_quality_note(quality_flags),
        boundary_suspicious=boundary_suspicious,
    )


def _coerce_float(value: object) -> float | None:
    """Return a float for numeric-looking HA state/attribute values."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _normalise_key(value: str) -> str:
    """Normalise a Home Assistant attribute key for alias matching."""
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _rain_unit(attributes: dict[str, object]) -> str | None:
    """Return the best available precipitation unit label."""
    return (
        attributes.get("precipitation_unit")
        or attributes.get("unit_of_measurement")
        or "mm"
    )


def _infer_sensor_window(entity_id: str, attributes: dict[str, object]) -> str:
    """Infer the reporting window for a numeric observed-rain sensor."""
    haystack = " ".join(
        [
            entity_id,
            str(attributes.get("friendly_name", "")),
            str(attributes.get("name", "")),
        ]
    ).lower()
    if "24" in haystack:
        return "24h"
    if "since 9" in haystack or "since_9" in haystack:
        return "since_9am"
    if "today" in haystack or "daily" in haystack:
        return "today"
    if "hour" in haystack:
        return "last_hour"
    return "configured_sensor"


def _resolve_rain_total_attribute(
    attributes: dict[str, object],
) -> tuple[str, float, str, str] | None:
    """Return the first numeric observed-rain total attribute."""
    normalised = {
        _normalise_key(str(key)): (str(key), value)
        for key, value in attributes.items()
    }
    for alias, (canonical_name, window, confidence) in RAIN_TOTAL_ATTRIBUTE_ALIASES.items():
        if alias not in normalised:
            continue
        source_name, attr_value = normalised[alias]
        numeric_attr = _coerce_float(attr_value)
        if numeric_attr is None:
            continue
        return source_name or canonical_name, numeric_attr, window, confidence
    return None


def _has_rain_rate_only(attributes: dict[str, object]) -> bool:
    """Return true when a source reports rate but not a usable total."""
    normalised = {_normalise_key(str(key)) for key in attributes}
    return bool(normalised & RAIN_RATE_ATTRIBUTE_ALIASES)


def _is_supervisor_rain_diagnostic_entity(
    entity_id: str,
    attributes: dict[str, object],
) -> bool:
    """Return whether a rain-looking entity is one of this integration's outputs."""
    object_id = entity_id.split(".", 1)[-1].lower()
    friendly_name = str(attributes.get("friendly_name", "")).lower()
    if not any(object_id.endswith(suffix) for suffix in SUPERVISOR_RAIN_DIAGNOSTIC_SUFFIXES):
        return False
    return "rachio" in object_id or "rachio" in friendly_name


def _normalise_weather_underground_station_id(station_id: object) -> str:
    """Return a stable Weather Underground station id."""
    return str(station_id or "").strip().upper()


def _weather_underground_http_error_reason(exc: urllib.error.HTTPError) -> str:
    """Name the HTTP status and Weather Underground's own message for it.

    A 401 carries the cause in its body ("API key is throttled", "Invalid
    apiKey"), and the status alone cannot tell those apart.
    """
    try:
        detail = exc.read(500).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - the body is diagnostic only
        detail = ""
    try:
        # The documented error body: {"errors": [{"error": {"message": ...}}]}
        detail = json.loads(detail)["errors"][0]["error"]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    detail = " ".join(str(detail).split())[:120]
    reason = f"Weather Underground station fetch failed with HTTP {exc.code}"
    if detail:
        reason += f": {detail}"
    reason += "."
    if exc.code == 401:
        reason += " Check this API key in your Weather Underground account."
    return reason


def _weather_underground_observed_utc(observation: object) -> datetime | None:
    """When the station took its reading, as a UTC time; None when it gives none."""
    if not isinstance(observation, dict):
        return None
    epoch = observation.get("epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool) and epoch > 0:
        try:
            return datetime.fromtimestamp(epoch, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(observation.get("obsTimeUtc") or "").strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def resolve_weather_underground_pws_actuals(
    station_id: object,
    api_key: object,
) -> RainActualsResolution:
    """Resolve observed rain directly from a Weather Underground PWS station."""
    station = _normalise_weather_underground_station_id(station_id)
    source_id = f"weather_underground_pws:{station}" if station else None
    if not station:
        return RainActualsResolution(
            value="unconfigured",
            unit=None,
            status="unconfigured",
            missing_input="rain_actuals_weather_station_unconfigured",
            reason="No Weather Underground station id is configured.",
            window="unconfigured",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
        )
    if WEATHER_UNDERGROUND_STATION_RE.fullmatch(station) is None:
        return RainActualsResolution(
            value="unavailable",
            unit=None,
            status="invalid_station_id",
            missing_input="rain_actuals_weather_station_invalid",
            reason="Configured Weather Underground station id is invalid.",
            window="unknown",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
        )
    key = str(api_key or "").strip()
    if not key:
        return RainActualsResolution(
            value="unconfigured",
            unit=None,
            status="api_key_missing",
            missing_input="rain_actuals_weather_station_api_key_missing",
            reason="No Weather Underground API key is configured.",
            window="unconfigured",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
        )

    query = urllib.parse.urlencode(
        {
            "apiKey": key,
            "stationId": station,
            "numericPrecision": "decimal",
            "format": "json",
            "units": "m",
        }
    )
    request = urllib.request.Request(
        f"{WEATHER_UNDERGROUND_CURRENT_URL}?{query}",
        headers={"User-Agent": "RachioSupervisor/0.2"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return RainActualsResolution(
            value="unavailable",
            unit="mm",
            status="provider_error",
            missing_input="rain_actuals_weather_station_unavailable",
            reason=_weather_underground_http_error_reason(exc),
            window="unknown",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return RainActualsResolution(
            value="unavailable",
            unit="mm",
            status="provider_error",
            missing_input="rain_actuals_weather_station_unavailable",
            reason=f"Weather Underground station fetch failed: {type(exc).__name__}",
            window="unknown",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
        )

    observations = payload.get("observations") if isinstance(payload, dict) else None
    observation = observations[0] if isinstance(observations, list) and observations else {}
    metric = observation.get("metric") if isinstance(observation, dict) else None
    precip_total = _coerce_float((metric or {}).get("precipTotal"))
    observed_at = str(observation.get("obsTimeLocal") or observation.get("obsTimeUtc") or "")
    observed_at_utc = _weather_underground_observed_utc(observation)
    if precip_total is None:
        return RainActualsResolution(
            value="not_reported",
            unit="mm",
            status="precip_total_missing",
            missing_input="rain_actuals_weather_station_precip_total_missing",
            reason="Weather Underground station did not report precipTotal.",
            window="today",
            confidence="none",
            source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
            source_id=source_id,
            observed_at=observed_at or None,
            observed_at_utc=observed_at_utc,
        )
    return RainActualsResolution(
        value=f"{precip_total:g}",
        unit="mm",
        status="ok",
        missing_input=None,
        reason="Observed rainfall total resolved from Weather Underground.",
        window="today",
        confidence="medium",
        source_type=RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
        source_id=source_id,
        observed_at=observed_at or None,
        observed_at_utc=observed_at_utc,
    )


def resolve_rain_actuals_entity(
    hass: HomeAssistant,
    entity_id: str | None,
) -> RainActualsResolution:
    """Resolve a configured observed-rain source into value/unit/status/reason."""
    if not entity_id:
        return RainActualsResolution(
            value="unconfigured",
            unit=None,
            status="unconfigured",
            missing_input="rain_actuals_unconfigured",
            reason="No observed rainfall total entity is configured.",
            window="unconfigured",
            confidence="none",
        )
    state = hass.states.get(entity_id)
    if state is None:
        return RainActualsResolution(
            value="unavailable",
            unit=None,
            status="missing",
            missing_input="rain_actuals_missing",
            reason="Configured observed rainfall entity is missing.",
            window="unknown",
            confidence="none",
        )
    attributes = dict(getattr(state, "attributes", {}) or {})
    if state.state in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
        return RainActualsResolution(
            value=str(state.state),
            unit=attributes.get("unit_of_measurement"),
            status="unavailable",
            missing_input="rain_actuals_unavailable",
            reason="Configured observed rainfall entity is not reporting a usable value.",
            window="unknown",
            confidence="none",
        )

    numeric_state = _coerce_float(state.state)

    if numeric_state is not None:
        window = _infer_sensor_window(str(entity_id), attributes)
        confidence = "high" if window == "24h" else "medium"
        return RainActualsResolution(
            value=f"{numeric_state:g}",
            unit=attributes.get("unit_of_measurement"),
            status="ok",
            missing_input=None,
            reason="Observed rainfall total resolved from a numeric Home Assistant entity.",
            window=window,
            confidence=confidence,
        )

    resolved_attribute = _resolve_rain_total_attribute(attributes)
    if resolved_attribute is not None:
        attr_name, numeric_attr, window, confidence = resolved_attribute
        return RainActualsResolution(
            value=f"{numeric_attr:g}",
            unit=_rain_unit(attributes),
            status="ok",
            missing_input=None,
            reason=f"Observed rainfall total resolved from the {attr_name} attribute.",
            window=window,
            confidence=confidence,
        )

    if _has_rain_rate_only(attributes):
        return RainActualsResolution(
            value="not_reported",
            unit=_rain_unit(attributes),
            status="rain_rate_only",
            missing_input="rain_actuals_rate_only",
            reason="Configured rain source exposes precipitation rate, but not an observed rainfall total.",
            window="instantaneous_rate",
            confidence="none",
        )

    if str(entity_id).startswith("weather."):
        return RainActualsResolution(
            value="not_reported",
            unit=attributes.get("precipitation_unit"),
            status="weather_no_observed_precipitation",
            missing_input="rain_actuals_weather_no_observed_precipitation",
            reason="Configured weather entity does not expose an observed rainfall total.",
            window="forecast_only",
            confidence="none",
        )

    return RainActualsResolution(
        value=str(state.state),
        unit=attributes.get("unit_of_measurement"),
        status="non_numeric",
        missing_input="rain_actuals_non_numeric",
        reason="Configured observed rainfall entity is not numeric.",
        window="unknown",
        confidence="none",
    )


def _iter_hass_states(hass: HomeAssistant) -> tuple[object, ...]:
    """Return all HA state objects when the state machine exposes them."""
    async_all = getattr(getattr(hass, "states", None), "async_all", None)
    if callable(async_all):
        return tuple(async_all())
    state_values = getattr(getattr(hass, "states", None), "_states", None)
    if isinstance(state_values, dict):
        return tuple(state_values.values())
    return ()


def discover_rain_source_candidates(
    hass: HomeAssistant,
    selected_entity_id: str | None = None,
) -> tuple[dict[str, object], ...]:
    """Discover plausible observed-rain sources already present in Home Assistant."""
    candidates: list[dict[str, object]] = []
    for state in _iter_hass_states(hass):
        entity_id = str(getattr(state, "entity_id", "") or "")
        if not entity_id:
            continue
        domain = entity_id.split(".", 1)[0]
        if domain not in RAIN_SOURCE_DOMAINS:
            continue
        attributes = dict(getattr(state, "attributes", {}) or {})
        if (
            entity_id != selected_entity_id
            and _is_supervisor_rain_diagnostic_entity(entity_id, attributes)
        ):
            continue
        friendly_name = str(attributes.get("friendly_name", ""))
        haystack = f"{entity_id} {friendly_name}".lower()
        has_rain_name = any(word in haystack for word in RAIN_HINT_WORDS)
        has_precip_device_class = str(attributes.get("device_class", "")).lower() in {
            "precipitation",
            "precipitation_intensity",
        }
        has_rain_unit = str(attributes.get("unit_of_measurement", "")).lower() in {
            "mm",
            "in",
            "inch",
            "inches",
        }
        has_total_attr = _resolve_rain_total_attribute(attributes) is not None
        if not (has_rain_name or has_precip_device_class or has_rain_unit or has_total_attr):
            continue
        resolution = resolve_rain_actuals_entity(hass, entity_id)
        if (
            entity_id != selected_entity_id
            and resolution.status in INVALID_RAIN_CANDIDATE_STATUSES
        ):
            continue
        score = 0
        if entity_id == selected_entity_id:
            score += 100
        if resolution.status == "ok":
            score += 50
        if resolution.confidence == "high":
            score += 20
        elif resolution.confidence == "medium":
            score += 10
        if entity_id.startswith("sensor."):
            score += 8
        if has_precip_device_class:
            score += 6
        if has_rain_name:
            score += 4
        candidates.append(
            {
                "entity_id": entity_id,
                "name": friendly_name or entity_id,
                "state": str(getattr(state, "state", "")),
                "unit": resolution.unit,
                "status": resolution.status,
                "window": resolution.window,
                "confidence": resolution.confidence,
                "reason": resolution.reason,
                "selected": entity_id == selected_entity_id,
                "_score": score,
            }
        )
    candidates.sort(key=lambda item: (-int(item["_score"]), str(item["entity_id"])))
    for item in candidates:
        item.pop("_score", None)
    return tuple(candidates[:12])


def apply_moisture_mapping(
    hass: HomeAssistant,
    schedules: tuple[ScheduleSnapshot, ...],
    schedule_moisture_map: dict[str, str],
    acknowledged_recommendation_ids: set[str],
    auto_moisture_write_schedule_entities: set[str] | None = None,
    last_write_status_by_rule: dict[str, str] | None = None,
    write_back_mode_enabled: bool = True,
    moisture_evidence_cache: dict[str, MoistureEvidenceCacheEntry] | None = None,
    current: datetime | None = None,
) -> tuple[ScheduleSnapshot, ...]:
    """Attach moisture mapping and banding to schedule snapshots."""
    auto_moisture_write_schedule_entities = auto_moisture_write_schedule_entities or set()
    last_write_status_by_rule = last_write_status_by_rule or {}
    current = current or dt_util.now()
    hydrated: list[ScheduleSnapshot] = []
    for schedule in schedules:
        mapped_entity_id = (
            schedule_moisture_map.get(schedule.schedule_entity_id or "")
            if schedule.schedule_entity_id
            else None
        )
        evidence = resolve_moisture_evidence(
            hass,
            mapped_entity_id,
            cache=moisture_evidence_cache,
            current=current,
        )
        moisture_entity_id = evidence.source_entity_id
        moisture_value = evidence.observed_value
        moisture_band = (
            "unmapped" if moisture_entity_id is None else _moisture_band(moisture_value)
        )
        moisture_last_updated = evidence.observed_at
        actionable_freshness = evidence.freshness in {"fresh", "recent"}
        write_allowed = bool(
            moisture_value is not None
            and actionable_freshness
            and "missing_sensor" not in evidence.quality_flags
            and "expired_sample" not in evidence.quality_flags
            and "stale_sample" not in evidence.quality_flags
        )
        recommended_write_allowed = bool(
            write_allowed and "boundary_value_needs_calibration" not in evidence.quality_flags
        )
        if moisture_entity_id is None:
            moisture_status = "No explicit moisture sensor is mapped for this schedule."
        elif evidence.quality_note == "sensor_sleeping_or_offline" and write_allowed:
            moisture_status = (
                "Mapped moisture sensor is not reporting, using the last valid dated observation."
            )
        elif evidence.quality_note == "non_numeric_state" and write_allowed:
            moisture_status = (
                "Mapped moisture sensor is nonnumeric, using the last valid dated observation."
            )
        elif evidence.quality_note == "stale_sample":
            moisture_status = "Mapped moisture sensor has stale dated evidence."
        elif evidence.quality_note == "expired_sample":
            moisture_status = "Mapped moisture sensor evidence has expired."
        elif evidence.quality_note == "missing_sensor":
            moisture_status = "Mapped moisture sensor is missing."
        elif evidence.quality_note == "boundary_value_needs_calibration":
            moisture_status = (
                "Mapped moisture sensor is repeatedly reporting a boundary value; calibration is needed."
            )
        else:
            moisture_status = "Mapped moisture sensor resolved as dated evidence."
        if schedule.moisture_write_back_ready != "ready":
            recommended_action = "resolve_write_back"
        elif moisture_entity_id is None:
            recommended_action = "map_moisture_sensor"
        elif evidence.quality_note in {
            "missing_sensor",
            "expired_sample",
            "stale_sample",
            "sensor_sleeping_or_offline",
            "non_numeric_state",
        } and not write_allowed:
            recommended_action = "repair_moisture_sensor"
        elif evidence.quality_note == "boundary_value_needs_calibration":
            recommended_action = "calibrate_moisture_sensor"
        elif schedule.policy_mode == "auto_catch_up_enabled" and schedule.catch_up_candidate == "eligible_auto":
            recommended_action = "review_auto_catch_up"
        elif moisture_band == "dry" and recommended_write_allowed:
            recommended_action = "write_moisture_now"
        else:
            recommended_action = "none"
        if recommended_action == "none":
            review_state = "clear"
        elif schedule.rule_id in acknowledged_recommendation_ids:
            review_state = "acknowledged"
        else:
            review_state = "pending_review"
        auto_write_enabled = bool(
            schedule.schedule_entity_id
            and schedule.schedule_entity_id in auto_moisture_write_schedule_entities
        )
        auto_write_status = "off"
        if auto_write_enabled:
            if not write_back_mode_enabled:
                auto_write_status = "blocked"
            elif (
                recommended_action == "write_moisture_now"
                and schedule.moisture_write_back_ready == "ready"
                and evidence.freshness == "fresh"
                and "boundary_value_needs_calibration" not in evidence.quality_flags
            ):
                auto_write_status = "eligible"
            elif recommended_action == "write_moisture_now":
                auto_write_status = "blocked"
            else:
                auto_write_status = "watching"
        write_value = moisture_value if write_allowed else None
        if write_value and schedule.moisture_write_back_ready == "ready":
            write_summary = f"Sensor {write_value}% -> Rachio zone moisture"
        elif write_value:
            write_summary = f"Sensor {write_value}% available; Rachio zone is not resolved"
        else:
            write_summary = "No usable moisture value to write"
        hydrated.append(
            ScheduleSnapshot(
                rule_id=schedule.rule_id,
                name=schedule.name,
                status=schedule.status,
                reason=schedule.reason,
                catch_up_candidate=schedule.catch_up_candidate,
                policy_mode=schedule.policy_mode,
                policy_basis=schedule.policy_basis,
                skip_event_id=schedule.skip_event_id,
                skip_event_ms=schedule.skip_event_ms,
                runtime_known=schedule.runtime_known,
                zone_count=schedule.zone_count,
                predicted_mm=schedule.predicted_mm,
                not_needed_reason=schedule.not_needed_reason,
                auto_block_reason=schedule.auto_block_reason,
                schedule_entity_id=schedule.schedule_entity_id,
                zone_entity_id=schedule.zone_entity_id,
                controller_zone_id=schedule.controller_zone_id,
                moisture_entity_id=moisture_entity_id,
                moisture_value=moisture_value,
                moisture_band=moisture_band,
                moisture_status=moisture_status,
                moisture_write_back_ready=schedule.moisture_write_back_ready,
                recommended_action=recommended_action,
                review_state=review_state,
                runtime_minutes=schedule.runtime_minutes,
                last_run_at=schedule.last_run_at,
                last_skip_at=schedule.last_skip_at,
                summary=schedule.summary,
                threshold_mm=schedule.threshold_mm,
                observed_mm=schedule.observed_mm,
                moisture_last_updated=moisture_last_updated,
                rachio_moisture_value=None,
                write_value=write_value,
                write_summary=write_summary,
                auto_moisture_write_enabled=auto_write_enabled,
                auto_moisture_write_status=auto_write_status,
                last_moisture_write_status=last_write_status_by_rule.get(schedule.rule_id),
                imported_image_path=schedule.imported_image_path,
                rachio_image_available=schedule.rachio_image_available,
                photo_import_status=schedule.photo_import_status,
                photo_import_reason=schedule.photo_import_reason,
                moisture_observed_value=evidence.observed_value,
                moisture_observed_at=evidence.observed_at,
                moisture_age_label=evidence.age_label,
                moisture_freshness=evidence.freshness,
                moisture_confidence=evidence.confidence,
                moisture_quality_note=evidence.quality_note,
                moisture_quality_flags=evidence.quality_flags,
                moisture_source_state=evidence.source_state,
                moisture_source_last_updated=evidence.source_last_updated,
                moisture_source_age_label=evidence.source_age_label,
                moisture_sampling_interval_seconds=evidence.sampling_interval_seconds,
                next_run_at=schedule.next_run_at,
                watering_days=schedule.watering_days,
            )
        )
    return tuple(hydrated)


def evaluate_cached_evidence_health(
    *,
    evidence: RachioEvidenceSnapshot | None,
    current: datetime,
) -> tuple[str, str, str]:
    """Return runtime health, reason, and webhook surface from cached evidence."""
    if evidence is None:
        return (
            "degraded",
            "Awaiting first reconcile.",
            "unknown",
        )
    if evidence.webhook_health != "registered":
        return (
            "degraded",
            "No valid Home Assistant-managed Rachio webhook is registered.",
            "registration_missing",
        )
    if evidence.last_event_at is None:
        return (
            "degraded",
            "No Rachio event history returned in the inspection window.",
            "stale",
        )
    latest_event_dt = datetime.fromisoformat(evidence.last_event_at)
    freshness = current - latest_event_dt
    if freshness > timedelta(hours=EXPECTED_EVENT_FRESHNESS_HOURS):
        return (
            "degraded",
            f"Latest Rachio event is older than {EXPECTED_EVENT_FRESHNESS_HOURS}h ({freshness}).",
            "stale",
        )
    return (
        "healthy",
        "Webhook registration present and event history is fresh.",
        "healthy",
    )


def moisture_action_label(action: str) -> str:
    """Return operator-facing copy for a moisture recommendation token."""
    return {
        "write_moisture_now": "Write ready",
        "resolve_write_back": "Resolve Rachio zone",
        "map_moisture_sensor": "Map sensor",
        "repair_moisture_sensor": "Check sensor",
        "calibrate_moisture_sensor": "Calibrate sensor",
        "review_auto_catch_up": "Review catch-up",
        "none": "No write needed",
        "pending_moisture_eval": "Awaiting evaluation",
    }.get(action, action.replace("_", " ").title())


def moisture_data_quality(moisture_band: str) -> str:
    """Classify whether a mapped moisture reading is usable for decisions."""
    if moisture_band in {"dry", "target", "wet"}:
        return "ok"
    if moisture_band == "unmapped":
        return "unmapped"
    if moisture_band in {"missing", "unavailable", "non_numeric"}:
        return f"sensor_{moisture_band}"
    return "unknown"


def _age_label(age_label: str | None) -> str:
    """Return an operator-facing age phrase from a compact age token."""
    if not age_label or age_label == "unknown":
        return "unknown"
    return f"{age_label} ago"


def moisture_quality_label(quality_note: str | None) -> str:
    """Return human-readable copy for one moisture quality token."""
    return {
        "missing_sensor": "Mapped sensor missing",
        "expired_sample": "No recent moisture sample",
        "stale_sample": "Stale moisture sample",
        "boundary_value_needs_calibration": "Calibration review",
        "sensor_sleeping_or_offline": "Sensor not reporting",
        "non_numeric_state": "Sensor state is not numeric",
    }.get(quality_note or "", "Evidence ok")


def moisture_last_check_in_label(schedule: ScheduleSnapshot) -> str:
    """Return the mapped sensor check-in label for one schedule."""
    if not schedule.moisture_entity_id:
        return "Last check-in: sensor not mapped"
    if not schedule.moisture_source_last_updated:
        return "Last check-in: not seen"
    if (
        schedule.moisture_observed_value in {None, STATE_UNAVAILABLE, STATE_UNKNOWN}
        and str(schedule.moisture_source_state or "").lower()
        in {STATE_UNKNOWN, STATE_UNAVAILABLE}
    ):
        return (
            f"Last check-in: {schedule.moisture_source_state} state "
            f"{_age_label(schedule.moisture_source_age_label)}"
        )
    return f"Last check-in: {_age_label(schedule.moisture_source_age_label)}"


def moisture_last_valid_label(schedule: ScheduleSnapshot) -> str:
    """Return the last valid moisture observation label for one schedule."""
    value = schedule.moisture_observed_value
    observed_at = schedule.moisture_observed_at
    if value is None and schedule.moisture_band in {"dry", "target", "wet"}:
        value = schedule.moisture_value
        observed_at = schedule.moisture_last_updated
    if value is None or value in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
        return "Last valid: none"
    if observed_at:
        return f"Last valid: {value}% - {_age_label(schedule.moisture_age_label)}"
    return f"Last valid: {value}%"


def moisture_sensor_evidence_label(schedule: ScheduleSnapshot) -> str:
    """Return a compact evidence line for dashboard moisture review rows."""
    return (
        f"{moisture_last_check_in_label(schedule)} - "
        f"{moisture_last_valid_label(schedule)}"
    )


def moisture_write_status_label(
    *,
    action_label: str,
    can_write: bool,
    write_value: str | None,
    write_summary: str,
) -> str:
    """Return a dashboard-safe write status label."""
    if can_write:
        return "Manual write ready"
    if write_value is None:
        return f"{action_label} - {write_summary}"
    return action_label


def moisture_review_posture(schedule: ScheduleSnapshot) -> tuple[str, int]:
    """Return moisture review copy and sort rank for one schedule."""
    flags = set(schedule.moisture_quality_flags)
    if "missing_sensor" in flags:
        return "Sensor not found", 3
    if "boundary_value_needs_calibration" in flags:
        return "Calibrate sensor", 1
    if schedule.moisture_freshness == "stale":
        return "Stale - no write", 3
    if schedule.moisture_freshness == "expired":
        return "No recent sample", 3
    if schedule.recommended_action == "write_moisture_now":
        if schedule.moisture_freshness == "recent":
            return "Recent sample - confirm before write", 0
        return "Write ready", 0
    if schedule.moisture_write_back_ready == "ready" and schedule.moisture_band == "dry":
        return "Dry - review", 1
    if schedule.moisture_band == "wet":
        return "Wet / no write", 2
    if schedule.moisture_band == "target":
        return "Moisture watch", 2
    if schedule.moisture_band == "dry":
        return "Dry / review", 1
    return "Unmapped", 4


def build_moisture_review_items(
    schedules: tuple[ScheduleSnapshot, ...],
) -> tuple[dict[str, object], ...]:
    """Build compact site-level moisture review items for dashboard use."""
    items: list[dict[str, object]] = []
    for schedule in schedules:
        if schedule.moisture_entity_id is None and schedule.moisture_band == "unmapped":
            continue
        posture_note, rank = moisture_review_posture(schedule)
        write_value = schedule.write_value
        if write_value is None and schedule.moisture_band in {"dry", "target", "wet"}:
            write_value = schedule.moisture_observed_value or schedule.moisture_value
        write_summary = schedule.write_summary
        if (
            write_summary == "No moisture write target."
            and write_value
            and schedule.moisture_write_back_ready == "ready"
        ):
            write_summary = f"Sensor {write_value}% -> Rachio zone moisture"
        action_label = moisture_action_label(schedule.recommended_action)
        can_write = bool(
            schedule.moisture_write_back_ready == "ready"
            and write_value is not None
            and schedule.moisture_freshness in {"fresh", "recent"}
        )
        items.append(
            {
                "schedule_name": schedule.name,
                "mapped_sensor": schedule.moisture_entity_id,
                "moisture_band": schedule.moisture_band,
                "posture_note": posture_note,
                "recommended_action": schedule.recommended_action,
                "recommended_action_label": action_label,
                "review_state": schedule.review_state,
                "moisture_write_back_ready": schedule.moisture_write_back_ready,
                "moisture_value": schedule.moisture_value,
                "sensor_value": schedule.moisture_value,
                "moisture_observed_value": schedule.moisture_observed_value,
                "moisture_observed_at": schedule.moisture_observed_at,
                "moisture_age_label": schedule.moisture_age_label,
                "moisture_freshness": schedule.moisture_freshness,
                "moisture_confidence": schedule.moisture_confidence,
                "moisture_quality_note": schedule.moisture_quality_note,
                "moisture_quality_label": moisture_quality_label(
                    schedule.moisture_quality_note
                ),
                "moisture_quality_flags": list(schedule.moisture_quality_flags),
                "moisture_source_state": schedule.moisture_source_state,
                "moisture_source_last_updated": schedule.moisture_source_last_updated,
                "moisture_source_age_label": schedule.moisture_source_age_label,
                "moisture_sampling_interval_seconds": schedule.moisture_sampling_interval_seconds,
                "last_check_in_label": moisture_last_check_in_label(schedule),
                "last_valid_moisture_label": moisture_last_valid_label(schedule),
                "sensor_evidence_label": moisture_sensor_evidence_label(schedule),
                "rachio_moisture_value": schedule.rachio_moisture_value or "not_reported",
                "write_value": write_value,
                "write_target_label": "Rachio zone moisture",
                "write_summary": write_summary,
                "write_status_label": moisture_write_status_label(
                    action_label=action_label,
                    can_write=can_write,
                    write_value=write_value,
                    write_summary=write_summary,
                ),
                "can_write": can_write,
                "auto_moisture_write_enabled": schedule.auto_moisture_write_enabled,
                "auto_moisture_write_status": schedule.auto_moisture_write_status,
                "last_moisture_write_status": schedule.last_moisture_write_status,
                "moisture_last_updated": schedule.moisture_last_updated,
                "data_quality": moisture_data_quality(schedule.moisture_band),
                "_rank": rank,
            }
        )
    items.sort(key=lambda item: (int(item["_rank"]), str(item["schedule_name"]).lower()))
    for item in items:
        item.pop("_rank", None)
    return tuple(items)


def _state_attr_value(hass: HomeAssistant, entity_id: str | None, keys: tuple[str, ...]) -> str | None:
    """Return the first non-empty attribute value from one HA entity."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    for key in keys:
        value = state.attributes.get(key)
        if value not in {None, ""}:
            return str(value)
    return None


def _state_attr_raw(hass: HomeAssistant, entity_id: str | None, keys: tuple[str, ...]) -> object | None:
    """Return the first non-empty raw attribute value from one HA entity."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    for key in keys:
        value = state.attributes.get(key)
        if value is not None and value != "":
            return value
    return None


def _watering_days(value: object | None) -> list[str]:
    """Normalize schedule day metadata into compact day chips."""
    if value is None or value == "":
        return []
    day_map = {
        "monday": "M",
        "mon": "M",
        "m": "M",
        "tuesday": "T",
        "tue": "T",
        "tues": "T",
        "wednesday": "W",
        "wed": "W",
        "w": "W",
        "thursday": "Th",
        "thu": "Th",
        "thur": "Th",
        "thurs": "Th",
        "friday": "F",
        "fri": "F",
        "f": "F",
        "saturday": "Sa",
        "sat": "Sa",
        "sunday": "Su",
        "sun": "Su",
    }
    if isinstance(value, (list, tuple, set)):
        parts = [str(part).strip() for part in value]
    else:
        parts = re.split(r"[,/| ]+", str(value))
    chips: list[str] = []
    for part in parts:
        key = part.strip().lower()
        chip = day_map.get(key)
        if chip and chip not in chips:
            chips.append(chip)
    return chips


RACHIO_DAY_CHIPS = {
    1: "M",
    2: "T",
    3: "W",
    4: "Th",
    5: "F",
    6: "Sa",
    7: "Su",
}


def _schedule_job_types(rule: dict[str, object]) -> tuple[str, ...]:
    """Return normalized Rachio schedule job type tokens."""
    value = rule.get("scheduleJobTypes")
    if isinstance(value, (list, tuple, set)):
        return tuple(str(item).upper() for item in value)
    if value:
        return (str(value).upper(),)
    return ()


def schedule_rule_watering_days(rule: dict[str, object]) -> tuple[str, ...]:
    """Return compact day chips from Rachio schedule rule metadata."""
    days: list[int] = []
    for job_type in _schedule_job_types(rule):
        match = re.fullmatch(r"DAY_OF_WEEK_([1-7])", job_type)
        if match:
            day = int(match.group(1))
            if day not in days:
                days.append(day)
    return tuple(RACHIO_DAY_CHIPS[day] for day in sorted(days))


def _rain_skip_state(schedule: ScheduleSnapshot) -> str:
    """Return a compact rain-skip state for zone cards."""
    if not schedule.last_skip_at:
        return "none"
    if schedule.observed_mm is None:
        return "skipped_unknown_rain"
    if schedule.threshold_mm is not None and schedule.observed_mm >= schedule.threshold_mm:
        return "skipped_rain_satisfied"
    if schedule.threshold_mm is not None:
        return "skipped_rain_shortfall"
    return "skipped"


def _matching_flow_alert(
    schedule: ScheduleSnapshot,
    flow_alerts: tuple[FlowAlertSnapshot, ...],
) -> FlowAlertSnapshot | None:
    """Return the best pending flow alert for one schedule."""
    schedule_words = normalize_words(schedule.name)
    for alert in flow_alerts:
        if alert.review_state != "pending_review":
            continue
        alert_words = normalize_words(alert.zone_name)
        if not alert_words:
            continue
        if alert_words.issubset(schedule_words) or schedule_words.issubset(alert_words):
            return alert
    return None


def _existing_local_zone_image_path(hass: HomeAssistant, slug: str) -> str | None:
    """Return the local zone image URL only when the HA www file exists."""
    config = getattr(hass, "config", None)
    path_getter = getattr(config, "path", None)
    if not callable(path_getter):
        return None
    image_path = Path(path_getter("www", "rachio-supervisor", "zones", f"{slug}.jpg"))
    if image_path.exists():
        return f"/local/rachio-supervisor/zones/{slug}.jpg"
    return None


def _cached_imported_zone_image_path(hass: HomeAssistant, zone_id: str | None) -> str | None:
    """Return the imported Rachio image URL only when the cached file exists."""
    if not zone_id:
        return None
    config = getattr(hass, "config", None)
    path_getter = getattr(config, "path", None)
    if not callable(path_getter):
        return None
    image_path, image_url = imported_zone_photo_paths(path_getter, zone_id)
    if image_path.exists():
        return image_url
    return None


def controller_schedule_rules(
    controller: dict[str, object],
) -> tuple[dict[str, object], ...]:
    """Discover fixed and Flex schedules once by vendor id."""
    rules = {}
    for key in ("scheduleRules", "flexScheduleRules"):
        for rule in controller.get(key, []) or []:
            if isinstance(rule, dict) and rule.get("id"):
                rules.setdefault(str(rule["id"]), rule)
    return tuple(rules.values())


def build_physical_zones(controller, linked_entities) -> tuple[dict[str, object], ...]:
    """Keep physical zone inventory independent from schedule policy targets."""
    zones = []
    rules = controller_schedule_rules(controller)
    for zone_id, zone in _controller_enabled_zone_map(controller).items():
        entity = match_zone_entity_by_controller_zone(
            zone_id, controller, linked_entities
        )
        memberships = []
        for rule in rules:
            if not rule.get("enabled") or zone_id not in _extract_rule_zone_ids(rule):
                continue
            durations = [
                positive_seconds(item.get("duration"))
                for item in rule.get("zones", [])
                if isinstance(item, dict) and str(item.get("zoneId")) == zone_id
            ]
            durations = [duration for duration in durations if duration is not None]
            memberships.append(
                {
                    "schedule_id": str(rule["id"]),
                    "duration_seconds": sum(durations) if durations else None,
                }
            )
        zones.append(
            {
                "zone_id": zone_id,
                "zone_name": str(zone.get("name") or zone_id),
                "zone_entity_id": entity.entity_id if entity else None,
                "schedules": memberships,
            }
        )
    return tuple(zones)


def build_physical_zone_overview(
    hass, schedules, flow_alerts, physical_zones, upcoming_runs, upcoming_runs_status
):
    """Project each enabled physical zone once, with its own runtime and forecast."""
    by_id = {schedule.rule_id: schedule for schedule in schedules}
    items = []
    matched_alerts = set()
    for zone in physical_zones:
        zone_id = zone["zone_id"]
        memberships = zone["schedules"]
        linked = [
            by_id[item["schedule_id"]]
            for item in memberships
            if item["schedule_id"] in by_id
        ]
        zone_runs = [
            run
            for run in upcoming_runs
            if not run["skipped"]
            and any(item["zone_id"] == zone_id for item in run["zones"])
        ]
        next_run = zone_runs[0] if zone_runs else None
        selected = next(
            (
                item
                for item in linked
                if next_run and item.rule_id == next_run["schedule_id"]
            ),
            linked[0] if linked else None,
        )
        duration = None
        if next_run:
            duration = next(
                item["duration_seconds"]
                for item in next_run["zones"]
                if item["zone_id"] == zone_id
            )
        elif len(memberships) == 1:
            duration = memberships[0]["duration_seconds"]
        minutes = max(1, round(duration / 60)) if duration else None
        if selected:
            projection = replace(
                selected,
                name=zone["zone_name"],
                controller_zone_id=zone_id,
                zone_entity_id=zone["zone_entity_id"],
                runtime_minutes=minutes or 3,
            )
            if selected.controller_zone_id != zone_id:
                # A schedule-level moisture mapping cannot be assigned to one
                # member of a multi-zone schedule by inference.
                projection = replace(
                    projection,
                    moisture_entity_id=None,
                    moisture_value=None,
                    moisture_band="unmapped",
                    moisture_observed_value=None,
                    moisture_observed_at=None,
                    moisture_age_label="unknown",
                    moisture_freshness="expired",
                    moisture_confidence="none",
                    moisture_quality_note="Schedule mapping is not an individual-zone measurement.",
                    moisture_quality_flags=(),
                    moisture_source_state=None,
                    moisture_source_last_updated=None,
                    moisture_source_age_label="unknown",
                    moisture_sampling_interval_seconds=None,
                    imported_image_path=None,
                    photo_import_status="disabled",
                    rachio_image_available=False,
                )
        else:
            projection = ScheduleSnapshot(
                rule_id="",
                name=zone["zone_name"],
                status="monitoring",
                reason="No enabled schedule references this zone.",
                catch_up_candidate="not_applicable",
                policy_mode="observe_only",
                policy_basis="No schedule policy.",
                schedule_entity_id=None,
                zone_entity_id=zone["zone_entity_id"],
                controller_zone_id=zone_id,
                moisture_entity_id=None,
                moisture_value=None,
                moisture_band="unmapped",
                moisture_status="No schedule mapping.",
                moisture_write_back_ready="zone_unresolved",
                recommended_action="none",
                review_state="none",
                runtime_minutes=minutes or 3,
                last_run_at=None,
                last_skip_at=None,
                summary="No enabled schedule references this zone.",
                threshold_mm=None,
                observed_mm=None,
            )
        row = dict(build_zone_overview_items(hass, (projection,), flow_alerts)[0])
        alert = _matching_flow_alert(projection, flow_alerts)
        if alert:
            matched_alerts.add(alert.rule_id)
        row.update(
            {
                "controller_zone_id": zone_id,
                "schedule_name": selected.name if selected else "",
                "schedule_names": [item.name for item in linked],
                "schedule_ids": [item.rule_id for item in linked],
                "schedule_policies": [
                    {
                        "schedule_id": item.rule_id,
                        "schedule_name": item.name,
                        "policy_mode": item.policy_mode,
                        "status": item.status,
                        "last_run_at": item.last_run_at,
                        "last_skip_at": item.last_skip_at,
                    }
                    for item in linked
                ],
                "quick_run_minutes": minutes,
                "runtime_minutes": minutes,
                "next_run": next_run["start"] if next_run else "not_reported",
                "next_run_end": next_run["end"] if next_run else None,
                "next_run_source": "rachio_upcoming_runs",
                "upcoming_runs_status": upcoming_runs_status,
                "next_run_cycle_soak": next_run["cycle_soak"] if next_run else None,
                "next_run_watering_seconds": duration if next_run else None,
                "next_run_elapsed_seconds": next_run["elapsed_seconds"]
                if next_run
                else None,
                "predicted_skips": [
                    run
                    for run in upcoming_runs
                    if run["skipped"]
                    and run["schedule_id"] in {item.rule_id for item in linked}
                ],
            }
        )
        items.append(row)
    items.extend(
        build_zone_overview_items(
            hass,
            (),
            tuple(
                alert for alert in flow_alerts if alert.rule_id not in matched_alerts
            ),
        )
    )
    return tuple(items)


def build_zone_overview_items(
    hass: HomeAssistant,
    schedules: tuple[ScheduleSnapshot, ...],
    flow_alerts: tuple[FlowAlertSnapshot, ...] = (),
    *,
    physical_zones: tuple[dict[str, object], ...] | None = None,
    upcoming_runs: tuple[dict[str, object], ...] = (),
    upcoming_runs_status: str = "unavailable",
) -> tuple[dict[str, object], ...]:
    """Build physical zone rows when fresh controller evidence is available."""
    if physical_zones is not None:
        return build_physical_zone_overview(
            hass, schedules, flow_alerts, physical_zones, upcoming_runs, upcoming_runs_status
        )
    items: list[dict[str, object]] = []
    matched_flow_alert_rule_ids: set[str] = set()
    for index, schedule in enumerate(schedules, start=1):
        slug = "-".join(sorted(normalize_words(schedule.name))) or f"zone-{index}"
        local_image_path = _existing_local_zone_image_path(hass, slug)
        imported_image_path = schedule.imported_image_path
        if (
            not imported_image_path
            and schedule.photo_import_status in {"cached", "imported"}
        ):
            imported_image_path = _cached_imported_zone_image_path(
                hass,
                schedule.controller_zone_id,
            )
        if local_image_path:
            image_path = local_image_path
            image_source = "local_override"
        elif imported_image_path:
            image_path = imported_image_path
            image_source = "rachio_import"
        else:
            image_path = ZONE_PLACEHOLDER_PATH
            image_source = "placeholder"
        next_run = _state_attr_value(
            hass,
            schedule.schedule_entity_id,
            (
                "next_run",
                "next_run_at",
                "next_scheduled_start",
                "next_start_time",
                "next_event",
            ),
        ) or schedule.next_run_at
        watering_days = _watering_days(
            _state_attr_raw(
                hass,
                schedule.schedule_entity_id,
                (
                    "watering_days",
                    "days",
                    "schedule_days",
                    "weekdays",
                    "day_chips",
                ),
            )
        ) or list(schedule.watering_days)
        plant_note = _state_attr_value(
            hass,
            schedule.schedule_entity_id,
            ("plant_note", "plants", "zone_note", "soil_note", "description"),
        )
        detail_note = _state_attr_value(
            hass,
            schedule.schedule_entity_id,
            ("detail_note", "watering_note", "emitters", "slope_note"),
        )
        schedule_state = "unknown"
        if schedule.schedule_entity_id:
            state = hass.states.get(schedule.schedule_entity_id)
            if state is not None:
                schedule_state = str(state.state)
        flow_alert = _matching_flow_alert(schedule, flow_alerts)
        if flow_alert:
            matched_flow_alert_rule_ids.add(flow_alert.rule_id)
        flow_alert_state = flow_alert.status if flow_alert else "none"
        rain_skip_state = _rain_skip_state(schedule)
        if schedule.last_skip_at:
            water_badge = "skip"
            water_icon = "mdi:weather-rainy"
        elif schedule.status == "completed_recently":
            water_badge = "watered"
            water_icon = "mdi:water-check"
        else:
            water_badge = "watch"
            water_icon = "mdi:calendar-clock"
        if schedule.recommended_action == "write_moisture_now":
            supervisor_badge = "moisture"
            supervisor_icon = "mdi:water-percent-alert"
        elif flow_alert:
            supervisor_badge = "flow"
            supervisor_icon = "mdi:pipe-leak"
        elif schedule.catch_up_candidate in {
            "eligible_auto",
            "review_recommended",
            "missed_run_review",
        }:
            supervisor_badge = "catch-up"
            supervisor_icon = "mdi:sprinkler-variant"
        else:
            supervisor_badge = "ok"
            supervisor_icon = "mdi:check-circle-outline"
        items.append(
            {
                "zone_name": schedule.name,
                "schedule_name": schedule.name,
                "schedule_entity_id": schedule.schedule_entity_id,
                "zone_entity_id": schedule.zone_entity_id,
                "image_path": image_path,
                "image_source": image_source,
                "suggested_image_path": f"/local/rachio-supervisor/zones/{slug}.jpg",
                "fallback_image_path": ZONE_PLACEHOLDER_PATH,
                "rachio_image_available": schedule.rachio_image_available,
                "photo_import_status": schedule.photo_import_status,
                "photo_import_reason": schedule.photo_import_reason,
                "quick_run_minutes": schedule.runtime_minutes,
                "schedule_state": schedule_state,
                "next_run": next_run or "not_reported",
                "watering_days": watering_days,
                "last_run_at": schedule.last_run_at,
                "last_skip_at": schedule.last_skip_at,
                "rain_skip_state": rain_skip_state,
                "water_badge": water_badge,
                "water_icon": water_icon,
                "supervisor_badge": supervisor_badge,
                "supervisor_icon": supervisor_icon,
                "moisture_band": schedule.moisture_band,
                "moisture_value": schedule.moisture_value,
                "moisture_observed_value": schedule.moisture_observed_value,
                "moisture_observed_at": schedule.moisture_observed_at,
                "moisture_age_label": schedule.moisture_age_label,
                "moisture_freshness": schedule.moisture_freshness,
                "moisture_confidence": schedule.moisture_confidence,
                "moisture_quality_note": schedule.moisture_quality_note,
                "moisture_quality_flags": list(schedule.moisture_quality_flags),
                "moisture_source_state": schedule.moisture_source_state,
                "moisture_source_last_updated": schedule.moisture_source_last_updated,
                "moisture_source_age_label": schedule.moisture_source_age_label,
                "moisture_sampling_interval_seconds": schedule.moisture_sampling_interval_seconds,
                "moisture_entity_id": schedule.moisture_entity_id,
                "flow_alert_state": flow_alert_state,
                "flow_review_state": flow_alert_state,
                "policy_mode": schedule.policy_mode,
                "runtime_minutes": schedule.runtime_minutes,
                "plant_note": plant_note or "",
                "detail_note": detail_note or schedule.summary,
            }
        )
    for alert in flow_alerts:
        if (
            alert.review_state != "pending_review"
            or alert.rule_id in matched_flow_alert_rule_ids
        ):
            continue
        items.append(
            {
                "zone_name": alert.zone_name,
                "schedule_name": "",
                "schedule_entity_id": None,
                "zone_entity_id": None,
                "image_path": ZONE_PLACEHOLDER_PATH,
                "image_source": "flow_alert_unmatched",
                "suggested_image_path": "",
                "fallback_image_path": ZONE_PLACEHOLDER_PATH,
                "rachio_image_available": False,
                "photo_import_status": "missing",
                "photo_import_reason": "No matched supervisor schedule row for this active flow alert.",
                "quick_run_minutes": None,
                "schedule_state": "unmatched",
                "next_run": "not_reported",
                "watering_days": [],
                "last_run_at": None,
                "last_skip_at": None,
                "rain_skip_state": "none",
                "water_badge": "watch",
                "water_icon": "mdi:calendar-alert",
                "supervisor_badge": "flow",
                "supervisor_icon": "mdi:pipe-leak",
                "moisture_band": "unmapped",
                "moisture_value": None,
                "moisture_observed_value": None,
                "moisture_observed_at": None,
                "moisture_age_label": "unknown",
                "moisture_freshness": "expired",
                "moisture_confidence": "none",
                "moisture_quality_note": None,
                "moisture_quality_flags": [],
                "moisture_source_state": None,
                "moisture_source_last_updated": None,
                "moisture_source_age_label": "unknown",
                "moisture_sampling_interval_seconds": None,
                "moisture_entity_id": None,
                "flow_alert_state": alert.status,
                "flow_review_state": alert.status,
                "flow_alert_rule_id": alert.rule_id,
                "flow_alert_kind": alert.alert_kind,
                "flow_alert_at": alert.alert_at,
                "policy_mode": "review",
                "runtime_minutes": None,
                "plant_note": "Flow alert needs review",
                "detail_note": alert.reason,
                "review_item_type": "unmatched_flow_alert",
            }
        )
    return tuple(items)


def choose_controller(
    devices: list[dict[str, object]],
    expected_zone_count: int,
    preferred_name: str,
) -> dict[str, object] | None:
    """Choose the best sprinkler controller for the linked site."""
    preferred_words = normalize_words(preferred_name)
    candidates: list[tuple[int, int, int, dict[str, object]]] = []
    for device in devices:
        zones = device.get("zones", [])
        if not isinstance(zones, list) or not zones:
            continue
        enabled_zones = [zone for zone in zones if zone.get("enabled", True)]
        enabled_count = len(enabled_zones)
        name_words = normalize_words(str(device.get("name", "")))
        overlap = len(preferred_words & name_words)
        score = -abs(enabled_count - expected_zone_count)
        candidates.append((overlap, score, enabled_count, device))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][3]


def _weather_probe_hints(
    payload: object,
    *,
    prefix: str,
    depth: int = 0,
    limit: int = 24,
) -> list[dict[str, str]]:
    """Return compact weather-related scalar hints from nested Rachio payloads."""
    if depth > 5 or limit <= 0:
        return []
    hints: list[dict[str, str]] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            path_l = path.lower()
            if isinstance(value, (dict, list, tuple)):
                hints.extend(
                    _weather_probe_hints(
                        value,
                        prefix=path,
                        depth=depth + 1,
                        limit=limit - len(hints),
                    )
                )
            elif any(word in path_l for word in WEATHER_PROBE_HINT_WORDS):
                hints.append({"path": path, "value": str(value)[:160]})
            if len(hints) >= limit:
                return hints[:limit]
    elif isinstance(payload, (list, tuple)):
        for index, value in enumerate(payload[:8]):
            path = f"{prefix}[{index}]"
            hints.extend(
                _weather_probe_hints(
                    value,
                    prefix=path,
                    depth=depth + 1,
                    limit=limit - len(hints),
                )
            )
            if len(hints) >= limit:
                return hints[:limit]
    return hints[:limit]


def build_rachio_weather_probe(
    controller: dict[str, object],
    forecast_payload: dict[str, object] | None,
) -> dict[str, object]:
    """Build diagnostics for Rachio weather-source hints without using forecasts as actuals."""
    hints = _weather_probe_hints(controller, prefix="controller")
    if forecast_payload:
        hints.extend(
            _weather_probe_hints(
                forecast_payload,
                prefix="forecast",
                limit=max(0, 24 - len(hints)),
            )
        )
    return {
        "status": "forecast_available" if forecast_payload else "forecast_unavailable",
        "source": "rachio_public_forecast",
        "used_for_actual_rain": False,
        "reason": (
            "Rachio forecast/source hints are diagnostic only; forecast precipitation is not treated as observed rainfall."
        ),
        "hints": hints[:24],
    }


def _weather_scalar(payload: dict[str, object], aliases: tuple[str, ...]) -> object | None:
    """Return the first present scalar value from a weather payload."""
    normalised = {
        _normalise_key(str(key)): value
        for key, value in payload.items()
        if not isinstance(value, (dict, list, tuple))
    }
    for alias in aliases:
        value = normalised.get(_normalise_key(alias))
        if value not in {None, ""}:
            return value
    return None


def _format_weather_amount(value: object, suffix: str) -> str | None:
    """Return a compact weather amount label."""
    numeric = _coerce_float(value)
    if numeric is None:
        return None
    return f"{numeric:g}{suffix}"


def _forecast_record(
    payload: object,
    label: str,
    units: str = "METRIC",
    display_units: str = "METRIC",
) -> dict[str, object] | None:
    """Return a compact weather forecast record from one Rachio payload node."""
    if not isinstance(payload, dict):
        return None
    summary = _weather_scalar(
        payload,
        ("weatherSummary", "summary", "condition", "weatherType"),
    )
    temperature = _weather_scalar(
        payload,
        ("temperature", "temp", "currentTemperature", "highTemperature"),
    )
    high = _weather_scalar(payload, ("highTemperature", "temperatureHigh", "temperatureMax", "maxTemp"))
    low = _weather_scalar(payload, ("lowTemperature", "temperatureLow", "temperatureMin", "minTemp"))
    precip = _weather_scalar(
        payload,
        ("calculatedPrecip", "precipAccumulation", "precipTotal", "precipitation"),
    )
    intensity = _weather_scalar(
        payload,
        ("precipIntensity", "precipRate", "precipitationIntensity"),
    )
    probability = _weather_scalar(
        payload,
        ("precipProbability", "precipitationProbability", "rainProbability"),
    )
    station_id = _weather_scalar(payload, ("weatherStationId", "stationId"))

    def metric(value, *, temperature=False):
        number = _coerce_float(value)
        if number is None:
            return None
        if units == "US":
            number = (number - 32) * 5 / 9 if temperature else number * 25.4
        return round(number, 1) if temperature else round(number, 2)

    def shown_temperature(value):
        if value is None:
            return None
        if display_units == "US":
            return _format_weather_amount(round(value * 9 / 5 + 32, 1), "F")
        return _format_weather_amount(value, "C")

    def shown_amount(value, metric_suffix, us_suffix):
        if value is None:
            return None
        if display_units == "US":
            return _format_weather_amount(round(value / 25.4, 2), us_suffix)
        return _format_weather_amount(value, metric_suffix)

    temperature = metric(temperature, temperature=True)
    high = metric(high, temperature=True)
    low = metric(low, temperature=True)
    precip = metric(precip)
    intensity = metric(intensity)
    parts: list[str] = []
    if summary:
        parts.append(str(summary))
    temp_label = shown_temperature(temperature)
    if temp_label:
        parts.append(temp_label)
    elif high is not None or low is not None:
        high_label = shown_temperature(high)
        low_label = shown_temperature(low)
        if high_label and low_label:
            parts.append(f"{low_label}-{high_label}")
        elif high_label:
            parts.append(f"high {high_label}")
        elif low_label:
            parts.append(f"low {low_label}")
    precip_label = shown_amount(precip, " mm", " in")
    if precip_label:
        parts.append(precip_label)
    intensity_label = shown_amount(intensity, " mm/h", " in/h")
    if intensity_label:
        parts.append(intensity_label)
    probability_label = _format_weather_amount(
        (float(probability) * 100 if _coerce_float(probability) is not None and float(probability) <= 1 else probability),
        "%",
    )
    if probability_label:
        parts.append(probability_label)

    if not parts and not station_id:
        return None
    return {
        "label": label,
        "summary": ", ".join(parts) if parts else "not reported",
        "weather_summary": str(summary) if summary is not None else None,
        "temperature_c": _coerce_float(temperature),
        "high_temperature_c": _coerce_float(high),
        "low_temperature_c": _coerce_float(low),
        "precip_mm": _coerce_float(precip),
        "precip_intensity_mm_per_hour": _coerce_float(intensity),
        "precip_probability_percent": _coerce_float(probability_label[:-1])
        if probability_label
        else None,
        "weather_station_id": str(station_id) if station_id is not None else None,
    }


def resolve_forecast_units(setting: object, ha_temperature_unit: object) -> str:
    """Return the unit system Rachio forecasts are read in for this site.

    Rachio's forecast does not label its units and can ignore the requested
    ``units`` (a metric account returns Celsius for ``units=US``), so the scale
    cannot be detected from a response. ``auto`` follows Home Assistant's unit
    system, and the setting corrects an account that differs from it.
    """
    if setting == FORECAST_UNITS_US:
        return "US"
    if setting == FORECAST_UNITS_METRIC:
        return "METRIC"
    return "US" if ha_temperature_unit == "\u00b0F" else "METRIC"


def _select_forecast_days(
    forecast_payload: dict[str, object], now: datetime | None
) -> tuple[object, list[tuple[str, object]], bool]:
    """Return the node for now, the labelled days ahead, and whether they are dated.

    Rachio returns a pool of days in no order and moves an arbitrary one of them
    to ``current``, so ``current`` is not always today and today may be missing
    from ``forecast``. Payloads without numeric ``time`` keep their given order.
    """
    current = forecast_payload.get("current")
    raw_forecast = forecast_payload.get("forecast")
    forecast = raw_forecast if isinstance(raw_forecast, list) else []

    def day_time(node: object) -> object:
        return node.get("time") if isinstance(node, dict) else None

    def is_dated(node: object) -> bool:
        return isinstance(day_time(node), (int, float))

    dated_forecast = [node for node in forecast if is_dated(node)]
    if forecast and not dated_forecast:
        labelled = [
            ("today" if index == 0 else "next", item)
            for index, item in enumerate(forecast[:2])
        ]
        return current, labelled, False

    # Undated nodes cannot be placed on a day, so they are left out rather than
    # turning off date selection for the days that are dated.
    forecast = dated_forecast
    timestamp = (now or dt_util.now()).timestamp()
    pool = [*forecast, current] if is_dated(current) else forecast
    days = sorted(pool, key=day_time)
    # A day starts at device-local midnight and lasts up to 25 hours across DST.
    today = next(
        (day for day in reversed(days) if timestamp - 90000 < day_time(day) <= timestamp),
        None,
    )
    following = next((day for day in days if day_time(day) > timestamp), None)
    labelled = []
    if today is not None:
        labelled.append(("today", today))
    if following is not None:
        labelled.append(("next", following))
    if not isinstance(current, dict):
        # A forecast-only payload still knows today; report it as now.
        return today, labelled, True
    if not is_dated(current) or (today is not None and day_time(current) == day_time(today)):
        return current, labelled, True
    return today, labelled, True


def build_rachio_weather_outlook(
    forecast_payload: dict[str, object] | None,
    *,
    units: str = "METRIC",
    display_units: str = "METRIC",
    now: datetime | None = None,
) -> dict[str, object]:
    """Build a read-only weather outlook without treating forecasts as actual rain."""
    if not forecast_payload:
        return {
            "status": "forecast_unavailable",
            "source": "rachio_public_forecast",
            "used_for_actual_rain": False,
            "heat_assist_state": "forecast_unavailable",
            "summary": "Forecast unavailable; heat assist has no weather outlook.",
            "action_label": "No heat top-up automation is implemented in v1.",
            "reason": "Rachio forecast payload was unavailable.",
            "current": None,
            "next": None,
            "forecast": [],
        }

    current_node, days, days_are_dated = _select_forecast_days(forecast_payload, now)
    current = _forecast_record(current_node, "current", units, display_units)
    forecast_items = []
    for label, item in days:
        record = _forecast_record(item, label, units, display_units)
        if record:
            forecast_items.append(record)
    next_record = next((item for item in forecast_items if item["label"] == "next"), None)
    if next_record is None and forecast_items and not days_are_dated:
        next_record = forecast_items[0]

    summary_parts = []
    if current:
        summary_parts.append(f"Now: {current['summary']}")
    if next_record:
        summary_parts.append(f"Next: {next_record['summary']}")
    summary = "; ".join(summary_parts) or "Forecast available; no compact weather summary reported."
    return {
        "status": "forecast_available",
        "days_dated": days_are_dated,
        "source": "rachio_public_forecast",
        "used_for_actual_rain": False,
        "heat_assist_state": "weather_outlook_only",
        "summary": summary[:255],
        "action_label": "No heat top-up automation is implemented in v1.",
        "reason": (
            "Rachio forecast is shown for heat/outlook context only; it is not observed rainfall evidence."
        ),
        "current": current,
        "next": next_record,
        "forecast": forecast_items,
    }


def schedule_runtime_minutes(rule: dict[str, object]) -> int:
    """Return the total schedule runtime in whole minutes."""
    total_duration = rule.get("totalDuration")
    if isinstance(total_duration, int) and total_duration > 0:
        return max(1, round(total_duration / 60))
    return 1


def in_safe_window(current: datetime, safe_window_end_hour: int) -> bool:
    """Return whether the current local time is still inside the safe window."""
    return current.hour < safe_window_end_hour


def moisture_write_block_reason(
    schedule: ScheduleSnapshot, *, automatic: bool = False
) -> str | None:
    """Return why this schedule's moisture value may not be written into Rachio.

    One set of rules for the manual, bulk and automatic writes. Automatic
    writes also need fresh (not merely recent) evidence.
    """
    if not schedule.controller_zone_id:
        return "zone_unresolved"
    value = schedule.write_value or schedule.moisture_value
    if value is None:
        return "missing_moisture_value"
    allowed = {"fresh"} if automatic else {"fresh", "recent"}
    if schedule.moisture_freshness not in allowed:
        return f"{schedule.moisture_freshness}_moisture_evidence"
    if "missing_sensor" in schedule.moisture_quality_flags:
        return "missing_moisture_sensor"
    if "boundary_value_needs_calibration" in schedule.moisture_quality_flags:
        return "moisture_needs_calibration"
    try:
        float(value)
    except (TypeError, ValueError):
        return "non_numeric_moisture_value"
    return None


def evaluate_catch_up_decision(
    *,
    current: datetime,
    schedules: tuple[ScheduleSnapshot, ...],
    controller_available: bool,
    rain_active: bool,
    rain_delay_active: bool,
    standby_active: bool,
    safe_window_end_hour: int,
    lockouts: dict[str, dict[str, object]],
    history_since: datetime | None = None,
    rain: RainContext = RainContext(),
    evidence: EvidenceContext = EvidenceContext(),
    blocked: dict[str, str] | None = None,
) -> dict[str, object]:
    """Evaluate the current site-level catch-up decision."""
    latest_decision: dict[str, object] = {
        "status": "not_needed",
        "reason": "monitoring",
        "schedule_name": None,
        "zone_label": None,
        "zone_entity_id": None,
        "runtime_minutes": 0,
        "summary": "No active catch-up candidate.",
        "decision_key": f"monitoring|{current.date().isoformat()}",
        "event_id": None,
    }
    if not schedules:
        latest_decision["reason"] = "no_discovered_schedules"
        return latest_decision

    concrete_defers: list[dict[str, object]] = []
    confirmed: list[dict[str, object]] = []
    for schedule in schedules:
        decision_key = (
            f"{schedule.rule_id}|{schedule.skip_event_id or schedule.last_skip_at or schedule.last_run_at or current.date().isoformat()}"
        )
        summary = schedule.summary or schedule.reason
        if schedule.policy_mode == "auto_catch_up_enabled":
            if schedule.catch_up_candidate == "eligible_auto":
                if not controller_available or standby_active:
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": "controller_unavailable",
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif evidence_reason := evidence_block_reason(evidence):
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": evidence_reason,
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif rain_active or rain_delay_active:
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": "rain_satisfied",
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif rain_reason := rain_block_reason(
                    observed_mm=schedule.observed_mm,
                    predicted_mm=schedule.predicted_mm,
                    threshold_mm=schedule.threshold_mm,
                    rain=rain,
                ):
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": rain_reason,
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif decision_key in lockouts or own_start_today(
                    lockouts, schedule.rule_id, controller_now(current, evidence.time_zone) or current
                ):
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": (
                                "start_failed"
                                if lockouts.get(decision_key, {}).get("status") == "failed"
                                else "duplicate_event_lockout"
                            ),
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif (
                    timing_reason := history_block_reason(
                        schedule.last_skip_at, history_since
                    )
                    or timing_block_reason(
                        schedule.last_skip_at,
                        controller_now(current, evidence.time_zone) or current,
                        safe_window_end_hour,
                    )
                ):
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": timing_reason,
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                elif structural := (
                    "zone_unresolved" if not schedule.zone_entity_id
                    else "multi_zone_schedule" if schedule.zone_count != 1
                    else "runtime_unknown" if not schedule.runtime_known
                    else schedule.auto_block_reason
                    or (blocked or {}).get(decision_key)
                ):
                    concrete_defers.append(
                        {
                            "status": "deferred",
                            "reason": structural,
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
                else:
                    confirmed.append(
                        {
                            "status": "confirmed",
                            "reason": "confirmed_skip",
                            "rule_id": schedule.rule_id,
                            "skip_event_ms": schedule.skip_event_ms,
                            "schedule_name": schedule.name,
                            "zone_label": schedule.zone_entity_id or schedule.name,
                            "zone_entity_id": schedule.zone_entity_id,
                            "runtime_minutes": schedule.runtime_minutes,
                            "summary": summary,
                            "decision_key": decision_key,
                            "event_id": None,
                        }
                    )
            elif schedule.catch_up_candidate == "not_needed":
                concrete_defers.append(
                    {
                        "status": "deferred",
                        "reason": schedule.not_needed_reason,
                        "schedule_name": schedule.name,
                        "zone_label": schedule.zone_entity_id or schedule.name,
                        "zone_entity_id": schedule.zone_entity_id,
                        "runtime_minutes": schedule.runtime_minutes,
                        "summary": summary,
                        "decision_key": decision_key,
                        "event_id": None,
                    }
                )
        elif schedule.catch_up_candidate == "review_recommended":
            concrete_defers.append(
                {
                    "status": "deferred",
                    "reason": "review_recommended",
                    "schedule_name": schedule.name,
                    "zone_label": schedule.zone_entity_id or schedule.name,
                    "zone_entity_id": schedule.zone_entity_id,
                    "runtime_minutes": schedule.runtime_minutes,
                    "summary": summary,
                    "decision_key": decision_key,
                    "event_id": None,
                }
            )

    if confirmed:
        confirmed.sort(key=lambda item: (int(item["runtime_minutes"]), str(item["schedule_name"])))
        return confirmed[0]
    if concrete_defers:
        concrete_defers.sort(key=lambda item: str(item["schedule_name"]))
        return concrete_defers[0]
    return latest_decision


def _format_mm(value: float | None) -> str:
    """Return a compact millimetre label."""
    if value is None:
        return "rain amount not reported"
    return f"{value:g} mm"


def _format_evidence_date(value: str | None) -> str:
    """Return a compact date label from an ISO timestamp."""
    if not value:
        return "unknown date"
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d")
    except ValueError:
        return value[:10]


def _decision_schedule(
    schedules: tuple[ScheduleSnapshot, ...],
    schedule_name: str | None,
) -> ScheduleSnapshot | None:
    """Return the schedule referenced by the current catch-up decision."""
    if not schedule_name:
        return None
    return next((schedule for schedule in schedules if schedule.name == schedule_name), None)


def build_catch_up_evidence_label(
    *,
    decision: dict[str, object],
    schedules: tuple[ScheduleSnapshot, ...],
    observed_rain_best_event: dict[str, object] | None,
    actual_rain_value: str,
    actual_rain_unit: str | None,
    actual_rain_window: str,
) -> str:
    """Return dashboard-facing catch-up evidence copy."""
    schedule = _decision_schedule(
        schedules,
        str(decision.get("schedule_name")) if decision.get("schedule_name") else None,
    )
    if schedule and schedule.last_skip_at:
        observed = _format_mm(schedule.observed_mm)
        threshold = (
            f"; threshold {_format_mm(schedule.threshold_mm)}"
            if schedule.threshold_mm is not None
            else ""
        )
        return (
            f"{schedule.name}: Rachio skip on {_format_evidence_date(schedule.last_skip_at)}; "
            f"{observed}{threshold}"
        )[:255]
    if schedule and schedule.last_run_at:
        return (
            f"{schedule.name}: last ran on {_format_evidence_date(schedule.last_run_at)}; "
            "no catch-up rain evidence"
        )[:255]
    if observed_rain_best_event:
        observed_mm = _coerce_float(observed_rain_best_event.get("observed_mm"))
        happened_at = (
            str(observed_rain_best_event.get("happened_at"))
            if observed_rain_best_event.get("happened_at")
            else str(observed_rain_best_event.get("latest_skip_happened_at") or "")
        )
        if observed_mm is not None:
            return (
                f"Latest Rachio rain evidence: {_format_mm(observed_mm)} on "
                f"{_format_evidence_date(happened_at)}"
            )[:255]
        if happened_at:
            return (
                f"Latest Rachio skip on {_format_evidence_date(happened_at)}; "
                "rain amount not reported"
            )[:255]
    if actual_rain_value not in {"", "unconfigured", "unavailable", "unknown", "not_reported"}:
        unit = actual_rain_unit or "mm"
        return f"Actual rain source: {actual_rain_value} {unit} ({actual_rain_window})"[:255]
    return "Actual-rain source unconfigured; no recent Rachio rain amount reported."


def build_catch_up_action_label(
    *,
    status: str,
    reason: str,
    schedule_name: str | None,
    runtime_minutes: int,
) -> str:
    """Return dashboard-facing catch-up action copy."""
    subject = schedule_name or "site"
    if status == "executed":
        return f"Ran {runtime_minutes} min catch-up for {subject}."
    if status == "confirmed":
        return f"Ready to run {runtime_minutes} min catch-up for {subject}."
    if status == "deferred":
        if reason == "review_recommended":
            return f"Review catch-up for {subject}; automatic run is not enabled."
        if reason == "rain_satisfied":
            return f"No catch-up for {subject}; rain evidence satisfied the skip."
        if reason == "outside_safe_window":
            return f"Deferred catch-up for {subject}; outside the safe window."
        if reason == "duplicate_event_lockout":
            return f"Skipped duplicate catch-up for {subject}; event is locked out."
        if reason == "controller_unavailable":
            return f"Deferred catch-up for {subject}; controller is unavailable."
        return f"Deferred catch-up for {subject}; {reason.replace('_', ' ')}."
    if status in {"not_needed", "monitoring"}:
        return "No catch-up action needed."
    return f"Catch-up status: {status.replace('_', ' ')}."


def build_rachio_evidence(
    client: RachioClient,
    linked_entities: LinkedRachioEntities,
    expected_zone_count: int,
    controller_available: bool,
    preferred_name: str,
    expected_webhook_id: str | None,
    expected_cloudhook_url: str | None,
    auto_catch_up_schedule_entities: set[str],
    auto_missed_run_schedule_entities: set[str],
    acknowledged_flow_alert_ids: set[str],
    import_zone_photos: bool = False,
    config_path=None,
    forecast_units: str = "METRIC",
    display_units: str = "METRIC",
) -> RachioEvidenceSnapshot:
    """Build a site-level evidence snapshot from the public Rachio API."""
    devices = client.list_person_devices()
    discovered_zone_count = len(linked_entities.zone_entities) or len(
        linked_entities.zone_switches
    )
    controller = choose_controller(
        devices,
        discovered_zone_count or expected_zone_count,
        preferred_name,
    )
    if controller is None:
        raise RachioClientError("No sprinkler controller with enabled zones was found.")

    controller_id = str(controller["id"])
    controller_name = str(controller.get("name", "Rachio Controller"))
    forecast_getter = getattr(client, "get_device_forecast", None)
    forecast_payload: dict[str, object] | None = None
    if callable(forecast_getter):
        try:
            forecast_payload = forecast_getter(controller_id, units=forecast_units)
            weather_source_probe = build_rachio_weather_probe(controller, forecast_payload)
        except RachioClientError as err:
            weather_source_probe = build_rachio_weather_probe(controller, None)
            weather_source_probe["reason"] = (
                "Rachio forecast/source probe failed and remains diagnostic only: "
                f"{str(err)[:220]}"
            )
    else:
        weather_source_probe = build_rachio_weather_probe(controller, None)
        weather_source_probe["reason"] = (
            "Rachio forecast/source probe unavailable in the current API adapter."
        )
    weather_outlook = build_rachio_weather_outlook(
        forecast_payload, units=forecast_units, display_units=display_units
    )
    if weather_source_probe.get("status") == "forecast_unavailable":
        weather_outlook["reason"] = weather_source_probe.get(
            "reason",
            weather_outlook["reason"],
        )
    upcoming_runs = ()
    upcoming_runs_status = "unavailable"
    upcoming_getter = getattr(client, "list_upcoming_runs", None)
    if callable(upcoming_getter):
        try:
            upcoming_runs = normalize_upcoming_runs(upcoming_getter(controller_id))
            upcoming_runs_status = "available"
        except (RachioClientError, ValueError):
            # A failed optional report must not break policy/evidence reconciliation,
            # or be shown as a successful empty calendar.
            upcoming_runs_status = "unavailable"
    now = dt_util.now()
    events = client.list_device_events(
        controller_id,
        start=now - timedelta(hours=EVENT_LOOKBACK_HOURS),
        end=now,
    )
    webhooks = client.list_device_webhooks(controller_id)
    matching_webhook = next(
        (
            hook
            for hook in webhooks
            if webhook_matches(hook, expected_webhook_id, expected_cloudhook_url)
        ),
        None,
    )
    if matching_webhook:
        webhook_health = "registered"
    elif webhooks:
        webhook_health = "mismatch"
    else:
        webhook_health = "missing"

    latest_event = max(events, key=lambda event: int(event["eventDate"]), default=None)
    latest_run = max(
        [
            event
            for event in events
            if event.get("type") in {"SCHEDULE_STATUS", "ZONE_STATUS"}
            and str(event.get("subType", "")).endswith(("STARTED", "COMPLETED", "STOPPED"))
        ],
        key=lambda event: int(event["eventDate"]),
        default=None,
    )
    latest_skip = max(
        [
            event
            for event in events
            if event.get("type") == "WEATHER_INTELLIGENCE"
            and "SKIP" in str(event.get("subType", ""))
        ],
        key=lambda event: int(event["eventDate"]),
        default=None,
    )
    observed_rain_state, observed_rain_status, observed_rain_best_event = observed_rain_24h(
        events,
        dt_util.now(),
    )

    completed_by_schedule = latest_event_by_schedule(
        events,
        "SCHEDULE_STATUS",
        ("SCHEDULE_COMPLETED",),
    )
    skipped_by_schedule = latest_event_by_schedule(
        events,
        "WEATHER_INTELLIGENCE",
        ("WEATHER_INTELLIGENCE_SKIP",),
    )

    rule_zone_map = {
        str(rule["id"]): rule_zone_ids(rule) for rule in controller_schedule_rules(controller)
    }
    schedule_snapshots: list[ScheduleSnapshot] = []
    for rule in controller_schedule_rules(controller):
        if not rule.get("enabled"):
            continue
        rule_id = str(rule["id"])
        name = str(rule.get("name", rule_id))
        matched_schedule_entity = next((entity for entity in linked_entities.schedule_entities
            if stable_id_matches(entity.unique_id, rule_id)), None)
        if matched_schedule_entity is None and not any(
            entity.unique_id for entity in linked_entities.schedule_entities
        ):
            matched_schedule_entity = match_schedule_entity(name, linked_entities)
        controller_zone_id = match_controller_zone_from_rule(rule, controller)
        matched_zone_entity = match_zone_entity_by_controller_zone(
            controller_zone_id, controller, linked_entities
        )
        imported_image_path = None
        photo_import_enabled = bool(import_zone_photos)
        photo_import_status = "disabled" if not photo_import_enabled else "missing"
        photo_import_reason = None if not photo_import_enabled else "config_path_unavailable"
        rachio_image_available = False
        if photo_import_enabled and callable(config_path):
            slug = "-".join(sorted(normalize_words(name))) or f"zone-{len(schedule_snapshots) + 1}"
            local_override = Path(
                config_path("www", "rachio-supervisor", "zones", f"{slug}.jpg")
            )
            if local_override.exists():
                photo_import_status = "cached"
                photo_import_reason = "local_override"
            else:
                photo_result = import_rachio_zone_photo(
                    client=client,
                    zone_id=controller_zone_id,
                    config_path=config_path,
                    import_enabled=True,
                )
                photo_import_status = photo_result.status
                photo_import_reason = photo_result.reason
                rachio_image_available = photo_result.rachio_image_available
                imported_path, imported_url = imported_zone_photo_paths(
                    config_path,
                    controller_zone_id or "",
                )
                if imported_path.exists():
                    imported_image_path = imported_url
        schedule_entity_id = (
            matched_schedule_entity.entity_id if matched_schedule_entity else None
        )
        zone_entity_id = matched_zone_entity.entity_id if matched_zone_entity else None
        if schedule_entity_id and schedule_entity_id in auto_missed_run_schedule_entities:
            policy_mode = "auto_missed_run_enabled"
            policy_basis = "Configured missed-run recovery opt-in."
        elif schedule_entity_id and schedule_entity_id in auto_catch_up_schedule_entities:
            policy_mode = "auto_catch_up_enabled"
            policy_basis = "Configured automatic catch-up opt-in."
        else:
            policy_mode = "observe_only"
            policy_basis = "Default observe-first schedule posture."
        moisture_write_back_ready = (
            "ready" if controller_zone_id and zone_entity_id else "zone_unresolved"
        )
        run_event = completed_by_schedule.get(rule_id)
        skip_event = skipped_by_schedule.get(rule_id)
        observed_mm = predicted_mm = threshold_mm = None
        if skip_event:
            observed_mm, predicted_mm, threshold_mm = parse_skip_rain(
                str(skip_event.get("summary", ""))
            )
        if run_event:
            status = "completed_recently"
            reason = summarize_event(run_event)
        elif skip_event:
            status = "skipped_recently"
            reason = summarize_event(skip_event)
        else:
            status = "monitoring"
            reason = "No recent completed or skipped schedule event in the inspection window."

        not_needed_reason = "rain_satisfied"
        auto_block_reason = None
        if skip_event and observed_mm is not None and threshold_mm is not None:
            since_skip = watering_since_skip(
                events,
                skip_event_ms=int(skip_event["eventDate"]),
                rule_id=rule_id,
                own_zone_ids=rule_zone_map[rule_id],
                rule_zone_map=rule_zone_map,
            )
            if since_skip == "ran":
                candidate = "not_needed"
                not_needed_reason = "watered_since_skip"
            elif since_skip == "unclear" and (
                controller_available and observed_mm < threshold_mm
            ):
                # Keep the recommendation; only the automatic start is held back.
                auto_block_reason = "events_unclear"
                candidate = (
                    "eligible_auto"
                    if policy_mode == "auto_catch_up_enabled"
                    else "review_recommended"
                )
            elif controller_available and observed_mm < threshold_mm:
                if policy_mode == "auto_catch_up_enabled":
                    candidate = "eligible_auto"
                else:
                    candidate = "review_recommended"
            else:
                candidate = "not_needed"
        elif (
            not skip_event
            and not run_event
            and policy_mode == "auto_missed_run_enabled"
        ):
            candidate = "missed_run_review"
        elif skip_event:
            candidate = "unknown"
        else:
            candidate = "not_applicable"

        schedule_snapshots.append(
            ScheduleSnapshot(
                rule_id=rule_id,
                name=name,
                status=status,
                reason=reason,
                catch_up_candidate=candidate,
                policy_mode=policy_mode,
                policy_basis=policy_basis,
                skip_event_id=str(skip_event.get("id") or skip_event["eventDate"]) if skip_event else None,
                skip_event_ms=int(skip_event["eventDate"]) if skip_event else None,
                runtime_known=isinstance(rule.get("totalDuration"), int)
                and rule["totalDuration"] > 0,
                zone_count=len(rule_zone_map[rule_id]),
                predicted_mm=predicted_mm,
                not_needed_reason=not_needed_reason,
                auto_block_reason=auto_block_reason,
                schedule_entity_id=schedule_entity_id,
                zone_entity_id=zone_entity_id,
                controller_zone_id=controller_zone_id,
                moisture_entity_id=None,
                moisture_value=None,
                moisture_band="unmapped",
                moisture_status="Moisture mapping not yet evaluated.",
                moisture_write_back_ready=moisture_write_back_ready,
                recommended_action="pending_moisture_eval",
                review_state="pending_moisture_eval",
                runtime_minutes=schedule_runtime_minutes(rule),
                last_run_at=event_dt(run_event).isoformat() if run_event else None,
                last_skip_at=event_dt(skip_event).isoformat() if skip_event else None,
                summary=reason,
                threshold_mm=threshold_mm,
                observed_mm=observed_mm,
                imported_image_path=imported_image_path,
                rachio_image_available=rachio_image_available,
                photo_import_status=photo_import_status,
                photo_import_reason=photo_import_reason,
                next_run_at=next((run["start"] for run in upcoming_runs
                    if run["schedule_id"] == rule_id and not run["skipped"]), None),
                watering_days=schedule_rule_watering_days(rule),
            )
        )

    schedule_snapshots.sort(key=lambda snapshot: snapshot.name.lower())
    return RachioEvidenceSnapshot(
        captured_at=now.isoformat(),
        controller_time_zone=str(controller.get("timeZone") or "") or None,
        rule_zone_ids=rule_zone_map,
        controller_name=controller_name,
        controller_id=controller_id,
        last_event_summary=summarize_event(latest_event),
        last_event_at=event_dt(latest_event).isoformat() if latest_event else None,
        last_run_summary=summarize_event(latest_run),
        last_run_at=event_dt(latest_run).isoformat() if latest_run else None,
        last_skip_summary=summarize_event(latest_skip),
        last_skip_at=event_dt(latest_skip).isoformat() if latest_skip else None,
        observed_rain_24h=observed_rain_state,
        observed_rain_status=observed_rain_status,
        observed_rain_best_event=observed_rain_best_event,
        webhook_count=len(webhooks),
        webhook_health=webhook_health,
        webhook_url=str(matching_webhook.get("url", "")) if matching_webhook else None,
        webhook_external_id=str(matching_webhook.get("externalId", ""))
        if matching_webhook
        else None,
        flow_alert_snapshots=build_flow_alert_snapshots(
            events,
            controller,
            acknowledged_flow_alert_ids,
        ),
        schedule_snapshots=tuple(schedule_snapshots),
        weather_source_probe=weather_source_probe,
        weather_outlook=weather_outlook,
        physical_zones=build_physical_zones(controller, linked_entities),
        upcoming_runs=upcoming_runs,
        upcoming_runs_status=upcoming_runs_status,
        upcoming_runs_updated_at=dt_util.now().isoformat() if upcoming_runs_status == "available" else None,
    )


def _keep_last_good_upcoming_runs(
    target: RachioEvidenceSnapshot,
    previous: RachioEvidenceSnapshot,
    current: datetime,
) -> None:
    """After a failed forecast request, keep the last good one while it is recent.

    The kept runs are marked ``stale`` and keep their fetch time, so one
    transient Rachio error does not blank every next run and the calendar.
    """
    retained = None
    if previous.upcoming_runs_status in {"available", "stale"}:
        retained = retain_last_good_runs(
            previous.upcoming_runs, previous.upcoming_runs_updated_at, current
        )
    if not retained:
        # Too old, or every kept run has ended: an empty calendar would look
        # like a quiet fortnight rather than a failed request.
        target.upcoming_runs = ()
        target.upcoming_runs_status = "unavailable"
        return
    target.upcoming_runs = retained
    target.upcoming_runs_status = "stale"
    target.upcoming_runs_updated_at = previous.upcoming_runs_updated_at


def _apply_schedule_next_runs(evidence: RachioEvidenceSnapshot) -> None:
    """Set each schedule's next run from the forecast the evidence now holds."""
    for schedule in evidence.schedule_snapshots:
        schedule.next_run_at = next(
            (
                run["start"]
                for run in evidence.upcoming_runs
                if run["schedule_id"] == schedule.rule_id and not run["skipped"]
            ),
            None,
        )


class CatchUpBlocked(ValueError):
    """A catch-up start was refused; `reason` says why."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or f"Catch-up was not started: {reason}.")
        self.reason = reason


def _lockout_store(hass: HomeAssistant, entry_id: str):
    """Return the persistent store for answered skips, or None where Home Assistant lacks one."""
    try:
        from homeassistant.helpers.storage import Store
    except ImportError:
        return None
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.catch_up_lockouts")


class RachioSupervisorCoordinator(DataUpdateCoordinator[SupervisorSnapshot]):
    """Scaffold coordinator for the public seed."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            logger=__import__("logging").getLogger(__name__),
            name=DOMAIN,
            update_interval=timedelta(minutes=5),
        )
        self.entry = entry
        self._cached_evidence: RachioEvidenceSnapshot | None = None
        self._last_upcoming_attempt: datetime | None = None
        self._last_moisture_write_status = "none"
        self._last_moisture_write_at: str | None = None
        self._last_moisture_write_schedule: str | None = None
        self._last_moisture_write_value: str | None = None
        self._acknowledged_recommendation_ids: set[str] = set()
        self._acknowledged_flow_alert_ids: set[str] = set()
        self._mode = "healthy"
        self._degraded_since: str | None = None
        self._healthy_reconciles = 0
        self._last_reconciliation: str | None = None
        self._last_success_at: str | None = None
        self._supervisor_reason = "Awaiting first reconcile."
        self._last_health_notification: str | None = None
        self._last_notified_decision_key: tuple[str, str, str] | None = None
        self._notified_auto_cleared_flow_alert_ids: set[str] = set()
        self._lockouts: dict[str, dict[str, object]] = {}
        self._store = _lockout_store(hass, entry.entry_id)
        self._lockouts_loaded = False
        self._history_since: datetime | None = None
        self._auto_moisture_write_lockouts: dict[str, dict[str, object]] = {}
        self._moisture_write_status_by_rule: dict[str, str] = {}
        self._moisture_evidence_cache: dict[str, MoistureEvidenceCacheEntry] = {}
        self._latest_catch_up_decision: dict[str, object] = {
            "status": "not_needed",
            "reason": "monitoring",
            "schedule_name": None,
            "zone_label": None,
            "runtime_minutes": 0,
            "summary": "No active catch-up candidate.",
            "decision_key": "monitoring",
            "event_id": None,
            "decision_at": None,
        }

    def clear_webhook_repair_issue(self) -> None:
        """Clear the webhook repair issue for this supervisor entry."""
        try:
            from homeassistant.helpers import issue_registry as ir
        except (ImportError, AttributeError):
            return
        ir.async_delete_issue(
            self.hass,
            DOMAIN,
            webhook_repair_issue_id(self.entry.entry_id),
        )

    def _update_webhook_repair_issue(
        self,
        *,
        evidence: RachioEvidenceSnapshot | None,
        linked_entry: ConfigEntry | None,
        expected_webhook_id: object | None,
        expected_cloudhook_url: object | None,
    ) -> None:
        """Create or clear the operator repair issue for webhook registration."""
        if evidence is None:
            return
        if evidence.webhook_health == "registered":
            self.clear_webhook_repair_issue()
            return
        if evidence.webhook_health not in {"missing", "mismatch"}:
            return
        try:
            from homeassistant.helpers import issue_registry as ir
        except (ImportError, AttributeError):
            return

        issue_key = webhook_repair_issue_id(self.entry.entry_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_key,
            data={
                "entry_id": self.entry.entry_id,
                "linked_entry_id": linked_entry.entry_id if linked_entry else None,
                "site_name": str(self.entry.title),
                "webhook_health": evidence.webhook_health,
                "webhook_count": evidence.webhook_count,
            },
            is_fixable=True,
            is_persistent=False,
            learn_more_url=(
                "https://github.com/david00769/ha-rachio-supervisor"
                "#webhook-repair"
            ),
            severity=ir.IssueSeverity.ERROR,
            translation_key="webhook_registration",
            translation_placeholders={
                "site_name": str(self.entry.title),
                "linked_entry_title": linked_entry.title if linked_entry else "missing",
                "webhook_health": evidence.webhook_health,
                "webhook_count": str(evidence.webhook_count),
            },
        )

    def record_moisture_write(
        self,
        *,
        status: str,
        schedule_name: str | None,
        moisture_value: str | None,
        rule_id: str | None = None,
    ) -> None:
        """Record the most recent moisture write result."""
        self._last_moisture_write_status = status
        self._last_moisture_write_at = dt_util.now().isoformat()
        self._last_moisture_write_schedule = schedule_name
        self._last_moisture_write_value = moisture_value
        if rule_id:
            self._moisture_write_status_by_rule[rule_id] = status

    def set_recommendation_acknowledged(
        self,
        *,
        rule_id: str,
        acknowledged: bool,
    ) -> None:
        """Set or clear runtime acknowledgement for one schedule recommendation."""
        if acknowledged:
            self._acknowledged_recommendation_ids.add(rule_id)
        else:
            self._acknowledged_recommendation_ids.discard(rule_id)

    def clear_flow_alert_review(self, rule_id: str | None = None) -> None:
        """Clear one flow-alert review item, or all eligible current items.

        Only alerts that have a verified post-alert calibration within the
        stable-baseline tolerance may be cleared from the Supervisor review
        queue. Alerts that still require calibration, lack a comparable prior
        baseline, or show a material baseline change must remain active.
        """
        snapshots = (
            self._cached_evidence.flow_alert_snapshots if self._cached_evidence else ()
        )
        if rule_id:
            snapshot = next(
                (snapshot for snapshot in snapshots if snapshot.rule_id == rule_id),
                None,
            )
            if snapshot is None:
                raise ValueError("The requested flow alert review item was not found.")
            if snapshot.status != "normal_after_calibration":
                raise ValueError(
                    "Flow alert review can only be cleared after a normal post-alert calibration comparison."
                )
            self._acknowledged_flow_alert_ids.add(rule_id)
            return
        cleared_any = False
        for snapshot in snapshots:
            if snapshot.status == "normal_after_calibration":
                self._acknowledged_flow_alert_ids.add(snapshot.rule_id)
                cleared_any = True
        if not cleared_any and snapshots:
            raise ValueError(
                "No flow alert review items are currently eligible for clear. A normal post-alert calibration comparison is required first."
            )

    def _auto_clear_stable_flow_alert_reviews(
        self,
        flow_alert_snapshots: tuple[FlowAlertSnapshot, ...],
    ) -> tuple[FlowAlertSnapshot, ...]:
        """Clear stable post-calibration flow reviews and return newly cleared items."""
        cleared: list[FlowAlertSnapshot] = []
        for alert in flow_alert_snapshots:
            if (
                alert.status == "normal_after_calibration"
                and alert.review_state == "pending_review"
            ):
                self._acknowledged_flow_alert_ids.add(alert.rule_id)
                alert.review_state = "cleared"
                cleared.append(alert)
        return tuple(cleared)

    def _should_reconcile(self, current: datetime) -> bool:
        """Return whether a full Rachio reconcile should run right now."""
        if self._last_reconciliation is None:
            return True
        last_reconcile = datetime.fromisoformat(self._last_reconciliation)
        safe_window_end_hour = int(
            ({**self.entry.data, **self.entry.options}).get(
                CONF_SAFE_WINDOW_END_HOUR,
                DEFAULT_SAFE_WINDOW_END_HOUR,
            )
        )
        health_reconcile_hour = int(
            ({**self.entry.data, **self.entry.options}).get(
                CONF_HEALTH_RECONCILE_HOUR,
                DEFAULT_HEALTH_RECONCILE_HOUR,
            )
        )
        health_reconcile_minute = int(
            ({**self.entry.data, **self.entry.options}).get(
                CONF_HEALTH_RECONCILE_MINUTE,
                DEFAULT_HEALTH_RECONCILE_MINUTE,
            )
        )
        if self._mode == "degraded" and self._degraded_since:
            degraded_since = datetime.fromisoformat(self._degraded_since)
            if current - degraded_since < timedelta(hours=DEGRADED_FAST_WINDOW_HOURS):
                return current - last_reconcile >= timedelta(minutes=15)
            return current - last_reconcile >= timedelta(minutes=55)
        if current.hour < safe_window_end_hour:
            return current - last_reconcile >= timedelta(minutes=10)
        health_time = current.replace(
            hour=health_reconcile_hour,
            minute=health_reconcile_minute,
            second=0,
            microsecond=0,
        )
        if current >= health_time:
            # One refresh per day, even after a restart that came late: the
            # last reconcile only counts if it was at or after today's time.
            return last_reconcile < health_time
        return False

    async def _async_refresh_upcoming_runs(
        self, client: RachioClient, current: datetime
    ) -> None:
        """Refresh only the optional forecast on a shared 15-minute budget."""
        self._last_upcoming_attempt = current
        evidence = self._cached_evidence
        if evidence is None:
            return
        try:
            payload = await self.hass.async_add_executor_job(
                client.list_upcoming_runs, evidence.controller_id
            )
            evidence.upcoming_runs = normalize_upcoming_runs(payload)
            evidence.upcoming_runs_status = "available"
            evidence.upcoming_runs_updated_at = current.isoformat()
        except (RachioClientError, ValueError):
            _keep_last_good_upcoming_runs(evidence, evidence, current)
        _apply_schedule_next_runs(evidence)

    def force_next_reconciliation(self) -> None:
        """Make the next refresh rebuild Rachio evidence instead of using cache."""
        self._last_reconciliation = None
        self._cached_evidence = None

    def _apply_health_transition(
        self, health_state: str, current: datetime, *, reconciled: bool = True
    ) -> str:
        """Update degraded/healthy mode bookkeeping and return effective mode.

        Only a real reconcile can count towards leaving degraded mode; a check
        of cached evidence can degrade the mode but never recover it.
        """
        mode = "degraded" if health_state != "healthy" else "healthy"
        if mode == "degraded":
            if self._mode != "degraded":
                self._degraded_since = current.isoformat()
            self._healthy_reconciles = 0
        else:
            if self._mode == "degraded":
                if reconciled:
                    self._healthy_reconciles += 1
                if self._healthy_reconciles >= 2:
                    self._degraded_since = None
            else:
                self._healthy_reconciles = 0
        self._mode = "degraded" if self._degraded_since else mode
        return self._mode

    async def _async_update_notification(
        self,
        *,
        notification_id: str,
        title: str,
        message: str,
        dismiss_when: bool = False,
    ) -> None:
        """Create or dismiss a persistent notification."""
        if dismiss_when:
            await self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": notification_id},
                blocking=True,
            )
            return
        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": title,
                "message": message,
                "notification_id": notification_id,
            },
            blocking=True,
        )

    async def _async_execute_auto_moisture_writes(
        self,
        *,
        linked_entry: ConfigEntry | None,
        api_key: object | None,
        schedules: tuple[ScheduleSnapshot, ...],
        current: datetime,
    ) -> None:
        """Execute explicitly enabled moisture write-back items conservatively."""
        if linked_entry is None or not api_key:
            return
        client = RachioClient(str(api_key))
        for schedule in schedules:
            if (
                not schedule.auto_moisture_write_enabled
                or schedule.auto_moisture_write_status != "eligible"
                or schedule.write_value is None
            ):
                continue
            if reason := moisture_write_block_reason(schedule, automatic=True):
                if reason == "non_numeric_moisture_value":
                    self.record_moisture_write(
                        status=f"auto_rejected_{reason}",
                        schedule_name=schedule.name,
                        moisture_value=schedule.write_value,
                        rule_id=schedule.rule_id,
                    )
                continue
            moisture_percent = max(0.0, min(100.0, float(schedule.write_value)))

            lockout = self._auto_moisture_write_lockouts.get(schedule.rule_id)
            if lockout:
                last_at = datetime.fromisoformat(str(lockout["at"]))
                cooldown = timedelta(hours=AUTO_MOISTURE_WRITE_COOLDOWN_HOURS)
                if current - last_at < cooldown:
                    self.record_moisture_write(
                        status="auto_skipped_cooldown",
                        schedule_name=schedule.name,
                        moisture_value=f"{moisture_percent:g}",
                        rule_id=schedule.rule_id,
                    )
                    continue

            try:
                await self.hass.async_add_executor_job(
                    client.set_zone_moisture_percent,
                    schedule.controller_zone_id,
                    moisture_percent,
                )
            except RachioClientError:
                self.record_moisture_write(
                    status="auto_rejected_api_error",
                    schedule_name=schedule.name,
                    moisture_value=f"{moisture_percent:g}",
                    rule_id=schedule.rule_id,
                )
                raise
            self._auto_moisture_write_lockouts[schedule.rule_id] = {
                "at": current.isoformat(),
                "value": f"{moisture_percent:g}",
            }
            self.record_moisture_write(
                status="auto_written",
                schedule_name=schedule.name,
                moisture_value=f"{moisture_percent:g}",
                rule_id=schedule.rule_id,
            )

    def _gauge_age(
        self,
        mode: str,
        entity_id: str,
        current: datetime,
        observed_at_utc: datetime | None = None,
    ) -> timedelta | None:
        """How long ago the rain source last reported; None when it gives no time."""
        if mode == RAIN_SOURCE_MODE_WEATHER_UNDERGROUND:
            return None if observed_at_utc is None else current - observed_at_utc
        if mode != RAIN_SOURCE_MODE_ENTITY or not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        reported = getattr(state, "last_reported", None)
        if not isinstance(reported, datetime) or reported.tzinfo is None:
            return None
        return current - reported

    async def _async_load_lockouts(self, current: datetime) -> None:
        """Load answered skips once. If they cannot be read, older skips are left alone.

        The first start-up time is saved the first time the store is found
        empty, so a restart before any start does not move it forward.
        """
        if getattr(self, "_lockouts_loaded", True):
            return
        self._lockouts_loaded = True
        store = getattr(self, "_store", None)
        missing = False
        try:
            data = await store.async_load() if store is not None else None
            missing = store is not None and data is None
        except Exception:  # unreadable store: behave as if there is no history
            data = None
        stored = data.get("lockouts") if isinstance(data, dict) else None
        if isinstance(stored, dict):
            self._lockouts = prune_lockouts(
                {str(key): value for key, value in stored.items() if isinstance(value, dict)},
                current,
            )
            self._history_since = None
            try:
                since = datetime.fromisoformat(str(data.get("history_since")))
                self._history_since = since if since.tzinfo is not None else None
            except ValueError:
                pass
        else:
            self._history_since = current
            if missing:
                await self._async_save_lockouts(current)

    async def _async_save_lockouts(self, current: datetime) -> bool:
        """Persist answered skips; False when saving raised, so nothing may start."""
        store = getattr(self, "_store", None)
        if store is None:
            return True
        kept = prune_lockouts(self._lockouts, current)
        self._lockouts.clear()  # in place: a running update holds this same dict
        self._lockouts.update(kept)
        payload: dict[str, object] = {"lockouts": self._lockouts}
        if self._history_since is not None:
            payload["history_since"] = self._history_since.isoformat()
        try:
            await store.async_save(payload)
        except Exception:
            return False
        return True

    async def _async_record_is_saved(self, decision_key: str) -> bool:
        """Read the file back with a fresh store; Home Assistant only logs a failed write."""
        if getattr(self, "_store", None) is None:
            return True
        try:
            data = await _lockout_store(self.hass, self.entry.entry_id).async_load()
        except Exception:
            return False
        record = (data.get("lockouts") or {}).get(decision_key) if isinstance(data, dict) else None
        return isinstance(record, dict) and record.get("status") == "starting"

    async def _async_fresh_block_reason(
        self, decision: dict[str, object]
    ) -> str | None:
        """Re-read Rachio events just before a start; any doubt means no start."""
        evidence = self._cached_evidence
        data = {**self.entry.data, **self.entry.options}
        linked_entry = self.hass.config_entries.async_get_entry(
            data.get(CONF_RACHIO_CONFIG_ENTRY_ID, "")
        )
        api_key = linked_entry.data.get(CONF_API_KEY) if linked_entry else None
        rule_id = str(decision.get("rule_id") or "")
        skip_ms = decision.get("skip_event_ms")
        if evidence is None or not api_key or not rule_id or skip_ms is None:
            return "fresh_check_unavailable"
        if rule_id not in evidence.rule_zone_ids:
            return "fresh_check_unavailable"
        now = dt_util.now()
        try:
            events = await self.hass.async_add_executor_job(
                partial(
                    RachioClient(str(api_key)).list_device_events,
                    evidence.controller_id,
                    start=now - timedelta(hours=EVENT_LOOKBACK_HOURS),
                    end=now,
                )
            )
        except (RachioClientError, ValueError):
            return "fresh_check_unavailable"
        since_skip = watering_since_skip(
            events,
            skip_event_ms=int(skip_ms),
            rule_id=rule_id,
            own_zone_ids=evidence.rule_zone_ids[rule_id],
            rule_zone_map=evidence.rule_zone_ids,
        )
        if since_skip == "ran":
            return "watered_since_skip"
        if since_skip == "unclear":
            return "events_unclear"
        zone_entity_id = str(decision.get("zone_entity_id") or "")
        zone_switches = tuple(getattr(self, "_zone_switches", ()))
        target = self.hass.states.get(zone_entity_id)
        zone_states = {}
        for entity_id in zone_switches:
            state = self.hass.states.get(entity_id)
            zone_states[entity_id] = state.state if state is not None else "unknown"
        try:
            upcoming = normalize_upcoming_runs(
                await self.hass.async_add_executor_job(
                    RachioClient(str(api_key)).list_upcoming_runs, evidence.controller_id
                )
            )
        except (RachioClientError, ValueError):
            return "upcoming_runs_unknown"
        return start_block_reason(
            target_state=target.state if target is not None else None,
            zone_states=zone_states,
            upcoming_runs=[run for run in upcoming if not run.get("skipped")],
            current=now,
            runtime_minutes=min(
                int(decision.get("runtime_minutes", 0) or 0), MAX_RUNTIME_MINUTES
            ),
        )

    async def _async_execute_catch_up_decision(
        self,
        decision: dict[str, object],
        *,
        current: datetime,
        source: str,
    ) -> dict[str, object]:
        """Execute one confirmed catch-up decision through the HA Rachio service."""
        if decision.get("status") != "confirmed":
            raise ValueError("No confirmed catch-up decision is ready to run.")
        zone_entity_id = decision.get("zone_entity_id")
        if not zone_entity_id:
            raise ValueError("The current catch-up decision has no resolved zone entity.")
        decision_key = str(decision.get("decision_key") or "")
        async with self.__dict__.setdefault("_start_lock", asyncio.Lock()):
            return await self._async_execute_locked(decision, current, source, decision_key)

    async def _async_execute_locked(
        self,
        decision: dict[str, object],
        current: datetime,
        source: str,
        decision_key: str,
    ) -> dict[str, object]:
        """Check, record and start as one step; callers hold the start lock."""
        zone_entity_id = decision.get("zone_entity_id")
        if decision_key and decision_key in self._lockouts:
            raise ValueError("The current catch-up decision was already executed.")
        if own_start_today(self._lockouts, str(decision.get("rule_id") or ""), current):
            raise CatchUpBlocked("duplicate_event_lockout")
        if recent := recent_start_block_reason(self._lockouts, current):
            raise CatchUpBlocked(recent)

        if block := await self._async_fresh_block_reason(decision):
            raise CatchUpBlocked(str(block))
        executed = dict(decision)
        executed["decision_at"] = executed.get("decision_at") or current.isoformat()
        self._lockouts[decision_key] = {
            "zone_label": executed.get("zone_label") or executed.get("schedule_name"),
            "decision_at": executed["decision_at"],
            "status": "starting",
            "source": source,
            "rule_id": executed.get("rule_id"),
            "started_at": current.isoformat(),
            "runtime_minutes": min(
                int(executed.get("runtime_minutes", 0) or 0), MAX_RUNTIME_MINUTES
            ),
        }
        if not await self._async_save_lockouts(current) or not await self._async_record_is_saved(
            decision_key
        ):
            del self._lockouts[decision_key]
            raise CatchUpBlocked(
                "start_not_recorded", "The catch-up start was not recorded, so it was not run."
            )
        try:
            await self.hass.services.async_call(
                "rachio",
                "start_watering",
                {
                    "entity_id": str(zone_entity_id),
                    "duration": min(
                        int(executed.get("runtime_minutes", 0) or 0), MAX_RUNTIME_MINUTES
                    ),
                },
                blocking=True,
            )
        except Exception as err:  # the start may or may not have happened: never retry it
            self._lockouts[decision_key]["status"] = "failed"
            await self._async_save_lockouts(current)
            raise CatchUpBlocked(
                "start_failed", f"The catch-up start failed and will not be retried: {err}"
            ) from err
        executed["status"] = "executed"
        executed["execution_source"] = source
        self._lockouts[decision_key]["status"] = "executed"
        self._latest_catch_up_decision = executed
        return executed

    async def async_run_catch_up_now(self) -> None:
        """Run the current confirmed catch-up candidate as an explicit operator action."""
        await self.async_request_refresh()
        decision = self._latest_catch_up_decision
        executed = await self._async_execute_catch_up_decision(
            decision,
            current=dt_util.now(),
            source="manual_service",
        )
        self._latest_catch_up_decision = executed

    def _forecast_units(self, data: dict[str, object]) -> str:
        """Return the unit system this site's Rachio forecast is read in."""
        return resolve_forecast_units(
            data.get(CONF_RACHIO_FORECAST_UNITS, DEFAULT_RACHIO_FORECAST_UNITS),
            self.hass.config.units.temperature_unit,
        )

    def _display_units(self) -> str:
        """Return the unit system weather summaries are written in for people."""
        return resolve_forecast_units(
            FORECAST_UNITS_AUTO, self.hass.config.units.temperature_unit
        )

    async def _async_update_data(self) -> SupervisorSnapshot:
        """Return the current site-level supervision snapshot."""
        current = dt_util.now()
        await self._async_load_lockouts(current)
        data = {**self.entry.data, **self.entry.options}
        observe_first = data.get(CONF_OBSERVE_FIRST, True)
        mode = "observe_only" if observe_first else "active_supervision"
        moisture_mode = data.get(CONF_ALLOW_MOISTURE_WRITE_BACK, False)
        notifications_enabled = data.get(
            CONF_ENABLE_PERSISTENT_NOTIFICATIONS,
            DEFAULT_ENABLE_PERSISTENT_NOTIFICATIONS,
        )
        safe_window_end_hour = int(
            data.get(CONF_SAFE_WINDOW_END_HOUR, DEFAULT_SAFE_WINDOW_END_HOUR)
        )
        action_posture = (
            "per_zone_opt_in_with_write_back_available"
            if moisture_mode
            else "per_zone_opt_in"
        )
        linked_entry = self.hass.config_entries.async_get_entry(
            data.get(CONF_RACHIO_CONFIG_ENTRY_ID, "")
        )
        linked_entry_title = linked_entry.title if linked_entry else "missing"
        linked_entry_state = linked_entry.state.value if linked_entry else "missing"
        linked_entities = discover_linked_entities(
            self.hass,
            data.get(CONF_RACHIO_CONFIG_ENTRY_ID, ""),
        )
        auto_catch_up_schedule_entities = {
            entity_id
            for entity_id in data.get(CONF_AUTO_CATCH_UP_SCHEDULES, [])
            if isinstance(entity_id, str)
        }
        auto_missed_run_schedule_entities = {
            entity_id
            for entity_id in data.get(CONF_AUTO_MISSED_RUN_SCHEDULES, [])
            if isinstance(entity_id, str)
        }
        auto_moisture_write_schedule_entities = {
            entity_id
            for entity_id in data.get(CONF_AUTO_MOISTURE_WRITE_SCHEDULES, [])
            if isinstance(entity_id, str)
        }
        schedule_moisture_map = {
            str(schedule_entity_id): str(moisture_entity_id)
            for schedule_entity_id, moisture_entity_id in data.get(
                CONF_SCHEDULE_MOISTURE_MAP, {}
            ).items()
            if schedule_entity_id and moisture_entity_id
        }
        notes: list[str] = []

        def state_value(entity_id: str | None) -> str:
            if not entity_id:
                return "missing"
            state = self.hass.states.get(entity_id)
            if state is None:
                return "missing"
            return str(state.state)

        def active_count(entity_ids: tuple[str, ...]) -> int:
            count = 0
            for entity_id in entity_ids:
                state = self.hass.states.get(entity_id)
                if state and state.state == "on":
                    count += 1
            return count

        missing_inputs: list[str] = []
        rain_source_mode = str(
            data.get(CONF_RAIN_SOURCE_MODE, DEFAULT_RAIN_SOURCE_MODE)
            or DEFAULT_RAIN_SOURCE_MODE
        )
        if rain_source_mode == RAIN_SOURCE_MODE_WEATHER_UNDERGROUND:
            station_id = _normalise_weather_underground_station_id(
                data.get(CONF_WEATHER_UNDERGROUND_STATION_ID, "")
            )
            rain_actuals_entity = (
                f"weather_underground_pws:{station_id}" if station_id else ""
            )
            rain_resolution = await self.hass.async_add_executor_job(
                resolve_weather_underground_pws_actuals,
                station_id,
                data.get(CONF_WEATHER_UNDERGROUND_API_KEY, ""),
            )
        elif rain_source_mode == RAIN_SOURCE_MODE_NONE:
            rain_actuals_entity = ""
            rain_resolution = RainActualsResolution(
                value="unconfigured",
                unit=None,
                status="unconfigured",
                missing_input="rain_actuals_unconfigured",
                reason="No observed rainfall source is configured.",
                window="unconfigured",
                confidence="none",
                source_type=RAIN_SOURCE_MODE_NONE,
            )
        else:
            rain_actuals_entity = str(data.get(CONF_RAIN_ACTUALS_ENTITY, "") or "")
            rain_resolution = resolve_rain_actuals_entity(self.hass, rain_actuals_entity)
        rain_source_candidates = discover_rain_source_candidates(
            self.hass,
            rain_actuals_entity if rain_source_mode == RAIN_SOURCE_MODE_ENTITY else None,
        )
        if rain_resolution.missing_input:
            missing_inputs.append(rain_resolution.missing_input)
        if rain_resolution.reason:
            notes.append(rain_resolution.reason)
        if data.get(CONF_IMPORT_RACHIO_ZONE_PHOTOS, DEFAULT_IMPORT_RACHIO_ZONE_PHOTOS):
            notes.append("Rachio zone photo import is enabled for this config entry.")

        connectivity = state_value(linked_entities.connectivity_entity_id)
        rain_state = state_value(linked_entities.rain_entity_id)
        rain_delay_state = state_value(linked_entities.rain_delay_entity_id)
        standby_state = state_value(linked_entities.standby_entity_id)

        if linked_entry is None:
            notes.append("Linked Home Assistant Rachio config entry was not found.")
        elif linked_entry.state != ConfigEntryState.LOADED:
            notes.append(f"Linked Home Assistant Rachio entry is {linked_entry.state.value}.")
        if connectivity == "missing":
            notes.append("Connectivity entity could not be discovered from the linked Rachio entry.")
        if not linked_entities.zone_switches:
            notes.append("No zone switches were discovered from the linked Rachio entry.")

        if linked_entry and linked_entry.state == ConfigEntryState.LOADED:
            health = "degraded"
        elif linked_entry and linked_entry.state in {
            ConfigEntryState.SETUP_IN_PROGRESS,
            ConfigEntryState.NOT_LOADED,
        }:
            health = "degraded"
        else:
            health = "unavailable"

        controller_name = "unknown"
        controller_id = "unknown"
        last_event_summary = "unavailable"
        last_event_at = None
        last_run_summary = "unavailable"
        last_run_at = None
        last_skip_summary = "unavailable"
        last_skip_at = None
        observed_rain_24h = "unknown"
        observed_rain_status = "not_reported"
        observed_rain_best_event = None
        webhook_count = 0
        webhook_health = "unknown"
        webhook_url = None
        webhook_external_id = None
        flow_alert_snapshots: tuple[FlowAlertSnapshot, ...] = ()
        schedule_snapshots: tuple[ScheduleSnapshot, ...] = ()
        weather_outlook: dict[str, object] | None = None

        api_key = linked_entry.data.get(CONF_API_KEY) if linked_entry else None
        expected_webhook_id = linked_entry.data.get(CONF_WEBHOOK_ID) if linked_entry else None
        expected_cloudhook_url = (
            linked_entry.data.get(CONF_CLOUDHOOK_URL) if linked_entry else None
        )
        do_reconcile = self._should_reconcile(current)
        if not api_key:
            notes.append("Linked Rachio entry does not expose an API key to the supervisor.")
            self._supervisor_reason = "Linked Rachio entry does not expose an API key to the supervisor."
        elif linked_entry and linked_entry.state == ConfigEntryState.LOADED and (
            do_reconcile or self._cached_evidence is None
        ):
            try:
                evidence = await self.hass.async_add_executor_job(
                    partial(
                        build_rachio_evidence,
                        forecast_units=self._forecast_units(data),
                        display_units=self._display_units(),
                    ),
                    RachioClient(str(api_key)),
                    linked_entities,
                    len(linked_entities.zone_switches),
                    connectivity not in {"off", "missing", "unavailable"},
                    data.get(CONF_SITE_NAME, self.entry.title),
                    str(expected_webhook_id) if expected_webhook_id else None,
                    str(expected_cloudhook_url) if expected_cloudhook_url else None,
                    auto_catch_up_schedule_entities,
                    auto_missed_run_schedule_entities,
                    self._acknowledged_flow_alert_ids,
                    bool(
                        data.get(
                            CONF_IMPORT_RACHIO_ZONE_PHOTOS,
                            DEFAULT_IMPORT_RACHIO_ZONE_PHOTOS,
                        )
                    ),
                    self.hass.config.path,
                )
            except RachioClientError as err:
                notes.append(f"Rachio API evidence fetch failed: {err}")
                if health == "healthy":
                    health = "degraded"
                self._supervisor_reason = f"Rachio API evidence fetch failed: {err}"
            else:
                previous_evidence = self._cached_evidence
                if (
                    evidence.upcoming_runs_status == "unavailable"
                    and previous_evidence is not None
                ):
                    _keep_last_good_upcoming_runs(evidence, previous_evidence, current)
                    _apply_schedule_next_runs(evidence)
                self._cached_evidence = evidence
                self._last_upcoming_attempt = current
                health, self._supervisor_reason, webhook_health = evaluate_cached_evidence_health(
                    evidence=evidence,
                    current=current,
                )
                effective_mode = self._apply_health_transition(health, current)
                self._last_reconciliation = current.isoformat()
                if health == "healthy":
                    self._last_success_at = self._last_reconciliation
                if notifications_enabled and self._last_health_notification != health:
                    await self._async_update_notification(
                        notification_id=f"{DOMAIN}_{self.entry.entry_id}_health",
                        title="Rachio Supervisor health",
                        message=self._supervisor_reason,
                        dismiss_when=health == "healthy",
                    )
                    self._last_health_notification = health
                notes.append(self._supervisor_reason)
        if (api_key and linked_entry and linked_entry.state == ConfigEntryState.LOADED
                and self._cached_evidence is not None
                and (self._last_upcoming_attempt is None
                     or current - self._last_upcoming_attempt >= timedelta(minutes=15))):
            await self._async_refresh_upcoming_runs(RachioClient(str(api_key)), current)
        if self._cached_evidence is not None and (
            not api_key or not linked_entry or linked_entry.state != ConfigEntryState.LOADED
        ):
            self._cached_evidence.upcoming_runs_status = "unavailable"
            self._cached_evidence.upcoming_runs = ()
            for schedule in self._cached_evidence.schedule_snapshots:
                schedule.next_run_at = None
        evidence = self._cached_evidence
        if evidence is not None:
            if linked_entry and linked_entry.state == ConfigEntryState.LOADED:
                health, self._supervisor_reason, cached_webhook_health = evaluate_cached_evidence_health(
                    evidence=evidence,
                    current=current,
                )
                if webhook_health == "unknown":
                    webhook_health = cached_webhook_health
                effective_mode = self._apply_health_transition(
                    health, current, reconciled=False
                )
            controller_name = evidence.controller_name
            controller_id = evidence.controller_id
            last_event_summary = evidence.last_event_summary
            last_event_at = evidence.last_event_at
            last_run_summary = evidence.last_run_summary
            last_run_at = evidence.last_run_at
            last_skip_summary = evidence.last_skip_summary
            last_skip_at = evidence.last_skip_at
            observed_rain_24h = evidence.observed_rain_24h
            observed_rain_status = evidence.observed_rain_status
            observed_rain_best_event = evidence.observed_rain_best_event
            webhook_count = evidence.webhook_count
            webhook_url = evidence.webhook_url
            webhook_external_id = evidence.webhook_external_id
            flow_alert_snapshots = evidence.flow_alert_snapshots
            auto_cleared_flow_alerts = self._auto_clear_stable_flow_alert_reviews(
                flow_alert_snapshots
            )
            weather_outlook = evidence.weather_outlook
            if webhook_health == "unknown":
                webhook_health = (
                    "healthy"
                    if evidence.webhook_health == "registered"
                    else "registration_missing"
                )
            self._update_webhook_repair_issue(
                evidence=evidence,
                linked_entry=linked_entry,
                expected_webhook_id=expected_webhook_id,
                expected_cloudhook_url=expected_cloudhook_url,
            )
            schedule_snapshots = apply_moisture_mapping(
                self.hass,
                evidence.schedule_snapshots,
                schedule_moisture_map,
                self._acknowledged_recommendation_ids,
                auto_moisture_write_schedule_entities,
                self._moisture_write_status_by_rule,
                bool(moisture_mode),
                self._moisture_evidence_cache,
                current,
            )
            if moisture_mode and auto_moisture_write_schedule_entities:
                try:
                    await self._async_execute_auto_moisture_writes(
                        linked_entry=linked_entry,
                        api_key=api_key,
                        schedules=schedule_snapshots,
                        current=current,
                    )
                except RachioClientError as err:
                    notes.append(f"Automatic moisture write-back failed: {err}")
                    self._supervisor_reason = f"Automatic moisture write-back failed: {err}"
                schedule_snapshots = apply_moisture_mapping(
                    self.hass,
                    evidence.schedule_snapshots,
                    schedule_moisture_map,
                    self._acknowledged_recommendation_ids,
                    auto_moisture_write_schedule_entities,
                    self._moisture_write_status_by_rule,
                    bool(moisture_mode),
                    self._moisture_evidence_cache,
                    current,
                )
            if not any(schedule.moisture_entity_id for schedule in schedule_snapshots):
                missing_inputs.append("no_active_schedule_moisture_mappings")
            if data.get(CONF_MOISTURE_SENSOR_ENTITIES, []) and not any(
                schedule.moisture_entity_id for schedule in schedule_snapshots
            ):
                notes.append(
                    "Candidate moisture sensors were configured, but no explicit schedule mapping is active."
                )
            for schedule in schedule_snapshots:
                if schedule.moisture_entity_id and schedule.moisture_quality_note:
                    missing_inputs.append(
                        f"moisture_sensor_problem:{schedule.name}:{schedule.moisture_quality_note}"
                    )
            context_controller_available = connectivity not in {"off", "missing", "unavailable"}
            self._zone_switches = tuple(linked_entities.zone_switches)
            blocked_starts: dict[str, str] = {}
            decision = {}
            evaluate_args = dict(
                current=current,
                schedules=schedule_snapshots,
                controller_available=context_controller_available,
                rain_active=rain_state == "on",
                rain_delay_active=rain_delay_state == "on",
                standby_active=standby_state == "on",
                safe_window_end_hour=safe_window_end_hour,
                lockouts=self._lockouts,
                history_since=self._history_since,
                evidence=EvidenceContext(
                    age=(
                        current - datetime.fromisoformat(evidence.captured_at)
                        if evidence.captured_at
                        else None
                    ),
                    health=health,
                    signals=(rain_state, rain_delay_state, standby_state),
                    time_zone=evidence.controller_time_zone,
                ),
                rain=RainContext(
                    source_configured=rain_source_mode != RAIN_SOURCE_MODE_NONE,
                    gauge_mm=gauge_mm(
                        rain_resolution.value, rain_resolution.unit, rain_resolution.status
                    ),
                    forecast_today_mm=forecast_today_mm(weather_outlook),
                    gauge_age=self._gauge_age(
                        rain_source_mode,
                        rain_actuals_entity,
                        current,
                        rain_resolution.observed_at_utc,
                    ),
                    gauge_age_required=rain_source_mode == RAIN_SOURCE_MODE_WEATHER_UNDERGROUND,
                    forecast_undated=(
                        isinstance(weather_outlook, dict)
                        and weather_outlook.get("status") == "forecast_available"
                        and weather_outlook.get("days_dated") is not True
                    ),
                ),
            )
            for _attempt in range(4):
                decision = evaluate_catch_up_decision(**evaluate_args, blocked=blocked_starts)
                decision["decision_at"] = current.isoformat()
                if not (
                    decision["status"] == "confirmed"
                    and not observe_first
                    and decision.get("zone_entity_id")
                ):
                    break
                try:
                    decision = await self._async_execute_catch_up_decision(
                        decision,
                        current=current,
                        source="automatic_supervision",
                    )
                    break
                except ValueError as err:
                    # Blocked, not started. Leave this one aside for this tick so it
                    # cannot hold up another confirmed schedule.
                    blocked_starts[str(decision["decision_key"])] = getattr(
                        err, "reason", "start_blocked"
                    )
            self._latest_catch_up_decision = decision
            if (
                notifications_enabled
                and decision["status"] in {"executed", "deferred"}
                # Already started: the next tick must not replace the "executed" notice.
                and decision.get("reason") != "duplicate_event_lockout"
            ):
                decision_key = (
                    str(decision["decision_key"]),
                    str(decision["status"]),
                    str(decision.get("reason")),
                )
                if self._last_notified_decision_key != decision_key:
                    schedule_name = decision.get("schedule_name") or "Irrigation zone"
                    if decision["status"] == "executed":
                        message = (
                            f"{schedule_name}: supervisor executed catch-up watering for "
                            f"{decision['runtime_minutes']} min.\n\n"
                            f"Reason: {decision['reason']}\n"
                            f"Evidence: {decision.get('summary','none')}"
                        )
                    else:
                        message = (
                            f"{schedule_name}: supervisor deferred catch-up.\n\n"
                            f"Reason: {decision['reason']}\n"
                            f"Evidence: {decision.get('summary','none')}"
                        )
                    await self._async_update_notification(
                        notification_id=f"{DOMAIN}_{self.entry.entry_id}_catchup",
                        title="Rachio Supervisor catch-up",
                        message=message,
                    )
                    self._last_notified_decision_key = decision_key

            active_flow_alerts = [
                alert
                for alert in flow_alert_snapshots
                if alert.review_state == "pending_review"
            ]
            newly_notified_auto_clears = [
                alert
                for alert in auto_cleared_flow_alerts
                if alert.rule_id not in self._notified_auto_cleared_flow_alert_ids
            ]
            if notifications_enabled and active_flow_alerts:
                alert = active_flow_alerts[0]
                await self._async_update_notification(
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}_flow_alert",
                    title="Rachio Supervisor flow alert",
                    message=(
                        f"{alert.zone_name}: {alert.alert_kind.replace('_', ' ')}.\n\n"
                        f"Status: {alert.status}\n"
                        f"Action: {alert.recommended_action}\n"
                        f"Evidence: {alert.reason}"
                    ),
                )
            elif notifications_enabled and newly_notified_auto_clears:
                alert = newly_notified_auto_clears[0]
                baseline_lines = ""
                if alert.baseline_delta_percent is not None:
                    baseline_lines = (
                        f"\nBaseline before: {alert.baseline_before_lpm} L/min"
                        f"\nBaseline after: {alert.baseline_after_lpm} L/min"
                        f"\nDelta: {alert.baseline_delta_percent:.1f}%"
                    )
                await self._async_update_notification(
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}_flow_alert",
                    title="Rachio Supervisor flow alert",
                    message="Flow alert review cleared.",
                    dismiss_when=True,
                )
                await self._async_update_notification(
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}_flow_alert_auto_clear",
                    title="Rachio Supervisor flow alert auto-cleared",
                    message=(
                        f"{alert.zone_name}: {alert.alert_kind.replace('_', ' ')} was auto-cleared "
                        "after investigation.\n\n"
                        "Evidence: a later native Rachio calibration baseline was found "
                        f"within Supervisor tolerance.{baseline_lines}"
                    ),
                )
                self._notified_auto_cleared_flow_alert_ids.update(
                    alert.rule_id for alert in newly_notified_auto_clears
                )
            elif notifications_enabled:
                await self._async_update_notification(
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}_flow_alert",
                    title="Rachio Supervisor flow alert",
                    message="Flow alert review cleared.",
                    dismiss_when=True,
                )

        ready_moisture_writes = [
            schedule
            for schedule in schedule_snapshots
            if schedule.moisture_write_back_ready == "ready"
            and schedule.moisture_freshness in {"fresh", "recent"}
            and schedule.write_value is not None
        ]
        ready_moisture_write_count = len(ready_moisture_writes)
        moisture_write_queue = (
            ", ".join(schedule.name for schedule in ready_moisture_writes[:5])
            if ready_moisture_writes
            else "none"
        )
        recommended_moisture_writes = [
            schedule
            for schedule in schedule_snapshots
            if schedule.recommended_action == "write_moisture_now"
        ]
        recommended_moisture_write_count = len(recommended_moisture_writes)
        recommended_moisture_write_queue = (
            ", ".join(schedule.name for schedule in recommended_moisture_writes[:5])
            if recommended_moisture_writes
            else "none"
        )
        active_recommendations = [
            schedule
            for schedule in schedule_snapshots
            if schedule.review_state == "pending_review"
        ]
        active_recommendation_count = len(active_recommendations)
        active_recommendation_queue = (
            ", ".join(schedule.name for schedule in active_recommendations[:5])
            if active_recommendations
            else "none"
        )
        acknowledged_recommendations = [
            schedule
            for schedule in schedule_snapshots
            if schedule.review_state == "acknowledged"
        ]
        acknowledged_recommendation_count = len(acknowledged_recommendations)
        acknowledged_recommendation_queue = (
            ", ".join(schedule.name for schedule in acknowledged_recommendations[:5])
            if acknowledged_recommendations
            else "none"
        )
        decision = self._latest_catch_up_decision
        catch_up_evidence_status = str(decision.get("status", "not_needed"))
        catch_up_evidence_reason = str(decision.get("reason", "monitoring"))
        catch_up_schedule_name = (
            str(decision.get("schedule_name"))
            if decision.get("schedule_name") is not None
            else None
        )
        catch_up_runtime_minutes = int(decision.get("runtime_minutes", 0) or 0)
        catch_up_summary = str(decision.get("summary", "No active catch-up candidate."))
        catch_up_decision_at = (
            str(decision.get("decision_at"))
            if decision.get("decision_at") is not None
            else None
        )
        catch_up_evidence_label = build_catch_up_evidence_label(
            decision=decision,
            schedules=schedule_snapshots,
            observed_rain_best_event=observed_rain_best_event,
            actual_rain_value=rain_resolution.value,
            actual_rain_unit=rain_resolution.unit,
            actual_rain_window=rain_resolution.window,
        )
        catch_up_action_label = build_catch_up_action_label(
            status=catch_up_evidence_status,
            reason=catch_up_evidence_reason,
            schedule_name=catch_up_schedule_name,
            runtime_minutes=catch_up_runtime_minutes,
        )
        last_catch_up_decision = (
            (
                f"{str(catch_up_decision_at)[:16].replace('T', ' ')} · "
                f"{catch_up_action_label}"
            )[:255]
            if catch_up_decision_at
            else catch_up_action_label
        )
        active_flow_alerts = [
            alert
            for alert in flow_alert_snapshots
            if alert.review_state == "pending_review"
        ]
        active_flow_alert_count = len(active_flow_alerts)
        flow_alert_queue = (
            ", ".join(alert.zone_name for alert in active_flow_alerts[:5])
            if active_flow_alerts
            else "none"
        )
        latest_flow_alert = flow_alert_snapshots[0] if flow_alert_snapshots else None
        last_flow_alert_decision = (
            (
                f"{latest_flow_alert.alert_at[:16].replace('T', ' ')}|"
                f"{latest_flow_alert.alert_kind}|"
                f"{latest_flow_alert.zone_name}|"
                f"{latest_flow_alert.status}"
            )[:255]
            if latest_flow_alert
            else "none"
        )
        data_completeness = "complete" if not missing_inputs else "warnings"
        moisture_review_items = build_moisture_review_items(schedule_snapshots)
        zone_overview_items = build_zone_overview_items(
            self.hass, schedule_snapshots, flow_alert_snapshots,
            physical_zones=evidence.physical_zones if evidence else (),
            upcoming_runs=evidence.upcoming_runs if evidence else (),
            upcoming_runs_status=evidence.upcoming_runs_status if evidence else "unavailable",
        )
        rain_source_label = (
            "Weather Underground"
            if rain_source_mode == RAIN_SOURCE_MODE_WEATHER_UNDERGROUND
            else rain_resolution.source_id
            or rain_actuals_entity
            or ("unconfigured" if rain_source_mode == RAIN_SOURCE_MODE_NONE else rain_source_mode)
        )

        return SupervisorSnapshot(
            health=health,
            supervisor_mode=self._mode,
            supervisor_reason=self._supervisor_reason,
            data_completeness=data_completeness,
            missing_inputs=tuple(missing_inputs),
            runtime_integrity=health,
            mode=mode,
            action_posture=action_posture,
            site_name=data.get(CONF_SITE_NAME, self.entry.title),
            linked_entry_title=linked_entry_title,
            linked_entry_state=linked_entry_state,
            rachio_config_entry_id=data.get(CONF_RACHIO_CONFIG_ENTRY_ID, ""),
            rain_actuals_entity=rain_actuals_entity,
            zone_count=int(data.get(CONF_ZONE_COUNT, 0)),
            configured_zone_count=len(linked_entities.zone_switches),
            active_zone_count=active_count(linked_entities.zone_switches),
            active_schedule_count=active_count(linked_entities.schedule_switches),
            connectivity=connectivity,
            rain_state=rain_state,
            rain_delay_state=rain_delay_state,
            standby_state=standby_state,
            actual_rain_value=rain_resolution.value,
            actual_rain_unit=rain_resolution.unit,
            rain_actuals_status=rain_resolution.status,
            rain_actuals_reason=rain_resolution.reason or "",
            rain_actuals_window=rain_resolution.window,
            rain_actuals_confidence=rain_resolution.confidence,
            controller_name=controller_name,
            controller_id=controller_id,
            last_event_summary=last_event_summary,
            last_event_at=last_event_at,
            last_run_summary=last_run_summary,
            last_run_at=last_run_at,
            last_skip_summary=last_skip_summary,
            last_skip_at=last_skip_at,
            observed_rain_24h=observed_rain_24h,
            observed_rain_status=observed_rain_status,
            observed_rain_best_event=observed_rain_best_event,
            webhook_count=webhook_count,
            webhook_health=webhook_health,
            webhook_url=webhook_url,
            webhook_external_id=webhook_external_id,
            ready_moisture_write_count=ready_moisture_write_count,
            moisture_write_queue=moisture_write_queue,
            recommended_moisture_write_count=recommended_moisture_write_count,
            recommended_moisture_write_queue=recommended_moisture_write_queue,
            active_recommendation_count=active_recommendation_count,
            active_recommendation_queue=active_recommendation_queue,
            acknowledged_recommendation_count=acknowledged_recommendation_count,
            acknowledged_recommendation_queue=acknowledged_recommendation_queue,
            catch_up_evidence_status=catch_up_evidence_status,
            catch_up_evidence_reason=catch_up_evidence_reason,
            catch_up_schedule_name=catch_up_schedule_name,
            catch_up_runtime_minutes=catch_up_runtime_minutes,
            catch_up_summary=catch_up_summary,
            catch_up_decision_at=catch_up_decision_at,
            catch_up_evidence_label=catch_up_evidence_label,
            catch_up_action_label=catch_up_action_label,
            last_catch_up_decision=last_catch_up_decision,
            active_flow_alert_count=active_flow_alert_count,
            flow_alert_queue=flow_alert_queue,
            last_flow_alert_decision=last_flow_alert_decision,
            last_reconciliation=self._last_reconciliation,
            last_moisture_write_status=self._last_moisture_write_status,
            last_moisture_write_at=self._last_moisture_write_at,
            last_moisture_write_schedule=self._last_moisture_write_schedule,
            last_moisture_write_value=self._last_moisture_write_value,
            last_refresh=current.isoformat(),
            notes=tuple(notes),
            moisture_review_items=moisture_review_items,
            zone_overview_items=zone_overview_items,
            rain_source_candidates=rain_source_candidates,
            rachio_weather_probe=evidence.weather_source_probe if evidence else None,
            weather_outlook=weather_outlook,
            discovered_entities={
                "connectivity": linked_entities.connectivity_entity_id,
                "rain": linked_entities.rain_entity_id,
                "rain_delay": linked_entities.rain_delay_entity_id,
                "standby": linked_entities.standby_entity_id,
                "zone_switches": list(linked_entities.zone_switches),
                "schedule_switches": list(linked_entities.schedule_switches),
                "entity_count": len(linked_entities.all_entities),
            },
            schedule_snapshots=schedule_snapshots,
            upcoming_runs=evidence.upcoming_runs if evidence else (),
            upcoming_runs_status=evidence.upcoming_runs_status if evidence else "unavailable",
            upcoming_runs_updated_at=evidence.upcoming_runs_updated_at if evidence else None,
            rain_source_mode=rain_source_mode,
            rain_source_label=rain_source_label,
            rain_source_observed_at=rain_resolution.observed_at,
        )
