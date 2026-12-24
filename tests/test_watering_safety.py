"""Watering-safety tests that drive the real coordinator update.

A fake Rachio client and fake Home Assistant states stand in for the world; the
tests count `rachio.start_watering` calls, never helper names. Nothing here
reaches Rachio, Home Assistant or a device.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import timezone, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import tests.test_supervisor_logic as base  # installs the Home Assistant stubs

from custom_components.rachio_supervisor import coordinator as coordinator_module
from custom_components.rachio_supervisor.const import WEBHOOK_CONST_ID
from custom_components.rachio_supervisor.coordinator import RachioSupervisorCoordinator
from custom_components.rachio_supervisor.discovery import (
    LinkedRachioEntities,
    ScheduleEntityRef,
    ZoneEntityRef,
)
from custom_components.rachio_supervisor.rachio_api import RachioClientError

SYDNEY = ZoneInfo("Australia/Sydney")
SKIP_SUMMARY = (
    "Skipped due to rain: observed {observed} mm and predicted {predicted} mm, "
    "threshold of 6.35 mm"
)


def ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


class FakeRachioClient:
    """Stands in for RachioClient; records calls and never touches a network."""

    def __init__(self, world: "World") -> None:
        self.world = world

    def list_person_devices(self):
        return [self.world.controller]

    def list_device_events(self, _controller_id, start=None, end=None):
        self.world.event_reads += 1
        if self.world.events_fail_after is not None and (
            self.world.event_reads > self.world.events_fail_after
        ):
            raise RachioClientError("events unavailable")
        return list(self.world.events)

    def list_device_webhooks(self, _controller_id):
        return [{"id": "hook", "url": "https://example.invalid/api/webhook/hook-id",
                 "externalId": WEBHOOK_CONST_ID + "test"}]

    def get_device_forecast(self, _controller_id, units=None):
        if self.world.forecast is None:
            raise RachioClientError("forecast unavailable")
        return self.world.forecast

    def list_upcoming_runs(self, _controller_id):
        if self.world.upcoming is None:
            raise RachioClientError("upcoming unavailable")
        return list(self.world.upcoming)


class World:
    """One controller, two single-zone schedules, a rain gauge and a clock."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 10, 3, 30, tzinfo=SYDNEY)
        self.events: list[dict[str, object]] = []
        self.upcoming: list[dict[str, object]] = []
        self.event_reads = 0
        self.gauge_reported: datetime | None = None
        self.events_fail_after: int | None = None
        self.controller = {
            "id": "controller-test",
            "name": "Test Controller",
            "timeZone": "Australia/Sydney",
            "zones": [{"id": f"zone-{i}", "name": f"Zone {i}", "enabled": True} for i in (1, 2, 3)],
            "scheduleRules": [
                {"id": "rule-a", "name": "Schedule A", "enabled": True,
                 "zones": [{"zoneId": "zone-1", "duration": 600}], "totalDuration": 600},
                {"id": "rule-b", "name": "Schedule B", "enabled": True,
                 "zones": [{"zoneId": "zone-2", "duration": 600}], "totalDuration": 600},
            ],
            "flexScheduleRules": [],
        }
        self.states = {
            "binary_sensor.conn": "on",
            "binary_sensor.rain": "off",
            "binary_sensor.delay": "off",
            "binary_sensor.standby": "off",
            "sensor.gauge": "0",
            "switch.zone_1": "off", "switch.zone_2": "off", "switch.zone_3": "off",
        }
        self.service_calls: list[tuple[str, str, dict]] = []
        self.linked = LinkedRachioEntities(
            connectivity_entity_id="binary_sensor.conn",
            rain_entity_id="binary_sensor.rain",
            rain_delay_entity_id="binary_sensor.delay",
            standby_entity_id="binary_sensor.standby",
            zone_switches=("switch.zone_1", "switch.zone_2", "switch.zone_3"),
            schedule_switches=("switch.sched_a", "switch.sched_b"),
            zone_entities=tuple(
                ZoneEntityRef(f"switch.zone_{i}", f"Zone {i}", f"device-zone-{i}") for i in (1, 2, 3)
            ),
            schedule_entities=(
                ScheduleEntityRef("switch.sched_a", "Schedule A", "rule-a"),
                ScheduleEntityRef("switch.sched_b", "Schedule B", "rule-b"),
            ),
            all_entities=(),
        )

    forecast = None

    def forecast_for_today(self, mm: float) -> None:
        midnight = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.forecast = {
            "current": {"time": int(midnight.timestamp()) - 86400, "calculatedPrecip": 0},
            "forecast": [
                {"time": int(midnight.timestamp()), "calculatedPrecip": mm},
                {"time": int(midnight.timestamp()) + 86400, "calculatedPrecip": 0},
            ],
        }

    def skip(self, when: datetime, *, rule="rule-a", event_id="evt-skip-1",
             observed="1.0", predicted="2.0") -> dict[str, object]:
        event = {"id": event_id, "eventDate": ms(when), "type": "WEATHER_INTELLIGENCE",
                 "subType": "WEATHER_INTELLIGENCE_SKIP", "scheduleId": rule,
                 "summary": SKIP_SUMMARY.format(observed=observed, predicted=predicted)}
        self.events.append(event)
        return event

    def watering(self, when: datetime, *, kind="SCHEDULE_STATUS", sub="SCHEDULE_COMPLETED",
                 rule=None, zone=None, event_id=None) -> dict[str, object]:
        event = {"id": event_id or f"evt-{len(self.events)}", "eventDate": ms(when),
                 "type": kind, "subType": sub, "summary": "watering"}
        if rule:
            event["scheduleId"] = rule
        if zone:
            event["zoneId"] = zone
        self.events.append(event)
        return event

    def at(self, hour: int, minute: int = 0, days: int = 0) -> datetime:
        return (self.now + timedelta(days=days)).replace(hour=hour, minute=minute)

    @property
    def starts(self) -> list[dict[str, object]]:
        return [data for domain, service, data in self.service_calls
                if (domain, service) == ("rachio", "start_watering")]


class FakeStore:
    """Stands in for Home Assistant's Store: one JSON blob, shared between coordinators."""

    def __init__(self, data=None, *, load_raises=False, save_raises=False,
                 lose_writes=False, world=None) -> None:
        self.data = data
        self.lose_writes = lose_writes  # like Home Assistant: a failed write is only logged
        self.load_raises = load_raises
        self.save_raises = save_raises
        self.world = world
        self.saves: list[dict] = []
        self.starts_seen_at_save: list[int] = []

    async def async_load(self):
        if self.load_raises:
            raise OSError("unreadable")
        return self.data

    async def async_save(self, data):
        if self.save_raises:
            raise OSError("disk full")
        if self.lose_writes:
            return
        self.starts_seen_at_save.append(len(self.world.starts) if self.world else -1)
        self.data = data
        self.saves.append(data)


class WateringCase(unittest.TestCase):
    """Builds the coordinator over a World and drives one update per tick."""

    auto_schedules = ["switch.sched_a"]
    observe_first = False

    def setUp(self) -> None:
        self.world = World()
        world = self.world

        async def executor(func, *args):
            return func(*args)

        async def service(domain, name, data=None, **_kwargs):
            world.service_calls.append((domain, name, dict(data or {})))

        def get_state(entity_id):
            if entity_id not in world.states:
                return None
            attributes = {"unit_of_measurement": "mm"} if entity_id == "sensor.gauge" else {}
            return SimpleNamespace(
                state=world.states[entity_id], attributes=attributes,
                last_reported=world.gauge_reported if entity_id == "sensor.gauge" else None,
            )

        linked_entry = SimpleNamespace(
            entry_id="rachio", title="Rachio",
            state=coordinator_module.ConfigEntryState.LOADED, data={"api_key": "key", "webhook_id": "hook-id"},
        )
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=get_state, async_all=lambda *_a: []),
            config=SimpleNamespace(
                path=lambda *parts: "/nonexistent/" + "/".join(parts),
                units=SimpleNamespace(temperature_unit="\u00b0C"),
            ),
            config_entries=SimpleNamespace(async_get_entry=lambda _id: linked_entry),
            async_add_executor_job=executor,
            services=SimpleNamespace(async_call=service),
        )
        self.entry = SimpleNamespace(
            entry_id="supervisor", title="Test",
            data={
                "rachio_config_entry_id": "rachio",
                "rain_source_mode": "home_assistant_entity",
                "rain_actuals_entity": "sensor.gauge",
                "enable_persistent_notifications": False,
                "observe_first": self.observe_first,
                "auto_catch_up_schedule_entities": list(self.auto_schedules),
            },
            options={},
        )
        self.store = FakeStore({"lockouts": {}}, world=world)
        self.coordinator = self.new_coordinator(self.store)
        for patcher in (
            patch.object(coordinator_module.dt_util, "now", lambda *_a: world.now),
            patch.object(coordinator_module, "RachioClient", lambda _key: FakeRachioClient(world)),
            patch.object(coordinator_module, "discover_linked_entities", lambda *_a: world.linked),
            patch.object(coordinator_module, "_lockout_store", lambda *_a: self.disk),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def new_coordinator(self, store) -> RachioSupervisorCoordinator:
        """A fresh coordinator, as after a restart or an options reload."""
        coordinator = RachioSupervisorCoordinator(self.hass, self.entry)
        coordinator.hass = self.hass
        coordinator._store = store
        self.disk = store  # what a fresh read of the saved file sees
        return coordinator

    def tick(self, when: datetime | None = None, *, reconcile: bool = True):
        """Run one coordinator update at `when` (default: the world's clock)."""
        if when is not None:
            self.world.now = when
        if reconcile:
            self.coordinator._last_reconciliation = None
        return asyncio.run(self.coordinator._async_update_data())

    def schedule(self, snapshot, rule_id="rule-a"):
        return next(s for s in snapshot.schedule_snapshots if s.rule_id == rule_id)


class ScheduleInBothListsTests(WateringCase):
    """A schedule chosen for both catch-up and missed-run recovery is never started."""

    def test_a_schedule_in_both_lists_stays_non_automatic(self) -> None:
        self.entry.data["auto_missed_run_schedule_entities"] = list(self.auto_schedules)
        self.world.skip(self.world.at(1))
        snapshot = self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertNotEqual(self.schedule(snapshot).catch_up_candidate, "eligible_auto")


class SkipIsFreshAndNothingRanSinceTests(WateringCase):
    """A skip may be caught up only while it is the same day, old enough and unanswered."""

    def test_baseline_a_fresh_unanswered_skip_starts_exactly_once(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(
            self.world.starts, [{"entity_id": "switch.zone_1", "duration": 10}]
        )

    def test_a_run_after_the_skip_blocks_the_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), rule="rule-a")
        snapshot = self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.schedule(snapshot).catch_up_candidate, "not_needed")

    def test_a_quick_run_with_no_ids_blocks_the_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), kind="ZONE_STATUS", sub="ZONE_STARTED")
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_a_zone_event_for_the_same_zone_blocks_the_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), kind="ZONE_STATUS", sub="ZONE_COMPLETED", zone="zone-1")
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_another_schedule_on_the_same_zone_blocks_the_start(self) -> None:
        self.world.controller["scheduleRules"][1]["zones"] = [{"zoneId": "zone-1", "duration": 600}]
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), rule="rule-b")
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_clearly_another_zone_does_not_block_the_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), rule="rule-b")  # other schedule, other zone
        self.world.watering(self.world.at(2, 5), kind="ZONE_STATUS", sub="ZONE_COMPLETED", zone="zone-3")
        self.tick()
        self.assertEqual(len(self.world.starts), 1)

    def test_a_run_before_the_skip_does_not_block_the_start(self) -> None:
        self.world.watering(self.world.at(0, 10), rule="rule-a")
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)

    def test_a_skip_from_an_earlier_day_never_starts(self) -> None:
        self.world.skip(self.world.at(5, days=-1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_a_skip_under_two_hours_old_waits_then_starts(self) -> None:
        self.world.skip(self.world.at(2))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.tick(self.world.at(4, 1))
        self.assertEqual(len(self.world.starts), 1)

    def test_nothing_starts_after_the_window_closes(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick(self.world.at(8, 30))
        self.assertEqual(self.world.starts, [])

    def test_observe_first_never_starts(self) -> None:
        self.entry.data["observe_first"] = True
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_decision_key_is_the_skip_event_id(self) -> None:
        self.world.skip(self.world.at(1), event_id="evt-skip-77")
        self.tick()
        self.assertEqual(
            self.coordinator._latest_catch_up_decision["decision_key"], "rule-a|evt-skip-77"
        )


class RecommendationsOutliveTheDayTests(WateringCase):
    """Recommendations are advice: they stay after midnight and clear once watered."""

    auto_schedules: list[str] = []
    observe_first = True

    def test_a_recommendation_from_yesterday_is_still_shown(self) -> None:
        self.world.skip(self.world.at(5, days=-1))
        self.assertEqual(self.schedule(self.tick()).catch_up_candidate, "review_recommended")

    def test_a_recommendation_clears_after_a_run(self) -> None:
        self.world.skip(self.world.at(5, days=-1))
        self.world.watering(self.world.at(2), rule="rule-a")
        self.assertEqual(self.schedule(self.tick()).catch_up_candidate, "not_needed")


class LockoutsSurviveRestartTests(WateringCase):
    """One skip is answered at most once, even across restarts and options reloads."""

    def test_a_restart_or_options_reload_does_not_water_the_same_skip_again(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)
        self.coordinator = self.new_coordinator(self.store)
        self.tick(self.world.at(3, 40))
        self.assertEqual(len(self.world.starts), 1)

    def test_a_missing_store_never_starts_a_skip_older_than_this_start_up(self) -> None:
        self.coordinator = self.new_coordinator(FakeStore(None, world=self.world))
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.world.skip(self.world.at(3, 45), event_id="evt-skip-2")
        self.tick(self.world.at(6, 0))
        self.assertEqual(len(self.world.starts), 1)  # a skip logged after start-up is fine

    def test_an_unreadable_store_never_starts_an_older_skip(self) -> None:
        self.coordinator = self.new_coordinator(FakeStore(None, load_raises=True, world=self.world))
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_the_lockout_is_saved_before_the_start_call(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.store.starts_seen_at_save[:1], [0])
        self.assertIn("rule-a|evt-skip-1", self.store.data["lockouts"])

    def test_a_save_that_raises_does_not_start_and_does_not_crash(self) -> None:
        self.coordinator = self.new_coordinator(
            FakeStore({"lockouts": {}}, save_raises=True, world=self.world)
        )
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_lockouts_older_than_eight_days_are_dropped_when_saved(self) -> None:
        old = self.world.at(1, days=-9).isoformat()
        recent = self.world.at(1, days=-2).isoformat()
        self.coordinator = self.new_coordinator(FakeStore(
            {"lockouts": {"rule-a|old": {"decision_at": old},
                          "rule-a|recent": {"decision_at": recent}}},
            world=self.world,
        ))
        self.world.skip(self.world.at(1))
        self.tick()
        saved = self.coordinator._store.data["lockouts"]
        self.assertNotIn("rule-a|old", saved)
        self.assertIn("rule-a|recent", saved)


class RainSeenAndExpectedTests(WateringCase):
    """Rain already seen plus rain still expected must stay under the threshold."""

    def start_with(self, *, gauge="1.0", observed="1.0", predicted="2.0") -> None:
        self.world.states["sensor.gauge"] = gauge
        self.world.skip(self.world.at(1), observed=observed, predicted=predicted)
        self.tick()

    def reason(self) -> str:
        return self.coordinator._latest_catch_up_decision["reason"]

    def test_gauge_plus_predicted_over_the_threshold_does_not_water(self) -> None:
        self.start_with(gauge="3", observed="1.0", predicted="5.0")  # 3 + 5 > 6.35
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "rain_satisfied")

    def test_observed_plus_predicted_over_the_threshold_does_not_water(self) -> None:
        self.start_with(gauge="0", observed="4.0", predicted="3.0")
        self.assertEqual(self.world.starts, [])

    def test_seen_rain_is_the_larger_of_the_skip_and_the_gauge_not_their_sum(self) -> None:
        self.start_with(gauge="2.0", observed="2.0", predicted="2.0")  # 2 + 2 < 6.35
        self.assertEqual(len(self.world.starts), 1)

    def test_a_usable_forecast_for_today_replaces_the_predicted_figure(self) -> None:
        self.world.forecast_for_today(0.5)
        self.start_with(gauge="1.0", observed="1.0", predicted="9.0")
        self.assertEqual(len(self.world.starts), 1)

    def test_a_wet_forecast_for_today_blocks_even_with_a_small_prediction(self) -> None:
        self.world.forecast_for_today(8.0)
        self.start_with(gauge="1.0", observed="1.0", predicted="0.0")
        self.assertEqual(self.world.starts, [])

    def test_a_skip_with_no_predicted_figure_and_no_forecast_waits(self) -> None:
        self.world.states["sensor.gauge"] = "1.0"
        event = self.world.skip(self.world.at(1))
        event["summary"] = "Skipped due to rain: observed 1.0 mm, threshold of 6.35 mm"
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "rain_forecast_unknown")

    def test_an_unavailable_gauge_waits(self) -> None:
        self.start_with(gauge="unavailable")
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "rain_gauge_unavailable")

    def test_inches_are_converted_before_comparing(self) -> None:
        self.hass.states.get = lambda entity: SimpleNamespace(
            state="0.3", attributes={"unit_of_measurement": "in"}
        ) if entity == "sensor.gauge" else None
        self.world.skip(self.world.at(1), observed="1.0", predicted="1.0")
        self.tick()  # 0.3 in = 7.6 mm, over the threshold
        self.assertEqual(self.world.starts, [])

    def test_no_rain_source_configured_waits(self) -> None:
        self.entry.data["rain_source_mode"] = "none"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "no_rain_source")


class EvidenceMustBeFreshAndClearTests(WateringCase):
    """Old evidence, an unhealthy link or an unclear signal means no start."""

    def reason(self) -> str:
        return self.coordinator._latest_catch_up_decision["reason"]

    def test_evidence_older_than_thirty_minutes_does_not_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)
        self.coordinator._lockouts.clear()
        self.coordinator._cached_evidence.captured_at = self.world.at(2, 50).isoformat()
        self.tick(reconcile=False)
        self.assertEqual(len(self.world.starts), 1)
        self.assertEqual(self.reason(), "evidence_stale")

    def test_evidence_from_the_future_does_not_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick(reconcile=True)
        self.coordinator._cached_evidence.captured_at = self.world.at(5, 0).isoformat()
        self.coordinator._lockouts.clear()
        self.tick(reconcile=False)
        self.assertEqual(self.reason(), "evidence_stale")

    def test_an_unhealthy_link_does_not_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.events_fail_after = 0
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_an_unknown_rain_delay_signal_does_not_start(self) -> None:
        self.world.states["binary_sensor.delay"] = "unavailable"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "controller_signal_unknown")

    def test_a_missing_standby_signal_does_not_start(self) -> None:
        del self.world.states["binary_sensor.standby"]
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_a_run_that_appears_just_before_the_start_stops_it(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick(reconcile=True)
        self.assertEqual(len(self.world.starts), 1)
        self.coordinator._lockouts.clear()
        self.world.watering(self.world.at(3, 31), rule="rule-a", zone="zone-1")
        self.tick(reconcile=False)  # cached evidence still says "nothing ran"
        self.assertEqual(len(self.world.starts), 1)

    def test_a_failed_fresh_read_does_not_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.events_fail_after = 1  # the evidence read works, the re-read fails
        self.tick()
        self.assertEqual(self.world.starts, [])


class ControllerClockTests(WateringCase):
    """Day and window are judged on the controller's own clock, not Home Assistant's."""

    def utc(self, local: datetime) -> datetime:
        return local.astimezone(timezone.utc)

    def test_a_home_assistant_running_in_utc_still_starts_in_the_controllers_morning(self) -> None:
        self.world.skip(datetime(2026, 11, 10, 1, 0, tzinfo=SYDNEY))
        self.tick(self.utc(datetime(2026, 11, 10, 7, 30, tzinfo=SYDNEY)))  # 20:30 UTC the day before
        self.assertEqual(len(self.world.starts), 1)

    def test_the_window_closes_on_the_controllers_clock(self) -> None:
        self.world.skip(datetime(2026, 11, 10, 1, 0, tzinfo=SYDNEY))
        self.tick(self.utc(datetime(2026, 11, 10, 8, 30, tzinfo=SYDNEY)))  # 21:30 UTC
        self.assertEqual(self.world.starts, [])

    def test_summer_time_starting_counts_real_elapsed_time(self) -> None:
        # 2026-10-04: clocks jump 02:00 to 03:00 in Sydney. 01:00 to 03:30 is 1.5 hours.
        self.world.now = datetime(2026, 10, 4, 3, 30, tzinfo=SYDNEY)
        self.world.skip(datetime(2026, 10, 4, 1, 0, tzinfo=SYDNEY))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.tick(datetime(2026, 10, 4, 4, 5, tzinfo=SYDNEY))
        self.assertEqual(len(self.world.starts), 1)

    def test_summer_time_ending_counts_real_elapsed_time(self) -> None:
        # 2027-04-04: clocks go back 03:00 to 02:00. 02:10 (first pass, +11) to
        # 03:30 (+10) is 2 hours 20 minutes really, but only 80 minutes on the wall clock.
        self.world.skip(datetime(2027, 4, 4, 2, 10, tzinfo=SYDNEY, fold=0))
        self.tick(datetime(2027, 4, 4, 3, 30, tzinfo=SYDNEY))
        self.assertEqual(len(self.world.starts), 1)

    def test_an_unknown_time_zone_never_starts(self) -> None:
        self.world.controller["timeZone"] = "Not/AZone"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"],
                         "controller_time_zone_unknown")

    def test_a_missing_time_zone_never_starts(self) -> None:
        del self.world.controller["timeZone"]
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])


class OneSafeStartTests(WateringCase):
    """The start itself: nothing else running, nothing due, a known target, never twice."""

    def reason(self) -> str:
        return self.coordinator._latest_catch_up_decision["reason"]

    def run_at(self, start: datetime, minutes: int = 10, *, skipped: bool = False) -> None:
        self.world.upcoming.append({
            "startTime": start.isoformat(), "endTime": (start + timedelta(minutes=minutes)).isoformat(),
            "scheduleRuleId": "rule-b", "skipped": skipped,
            "zones": [] if skipped else [{"zoneId": "zone-2", "zoneNumber": 2,
                                          "zoneName": "Two", "duration": minutes * 60}],
        })

    def test_a_zone_that_is_on_blocks_the_start(self) -> None:
        self.world.states["switch.zone_3"] = "on"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "watering_in_progress")

    def test_a_zone_that_cannot_be_read_is_not_taken_to_be_off(self) -> None:
        self.world.states["switch.zone_3"] = "unavailable"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_an_unavailable_target_zone_blocks_the_start(self) -> None:
        self.world.states["switch.zone_1"] = "unavailable"
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertNotEqual(self.coordinator._latest_catch_up_decision["status"], "executed")

    def test_a_scheduled_run_starting_within_the_runtime_blocks_the_start(self) -> None:
        self.run_at(self.world.at(3, 36))
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "run_due_soon")

    def test_a_scheduled_run_in_progress_during_a_soak_pause_blocks_the_start(self) -> None:
        self.run_at(self.world.at(3, 20), minutes=30)  # no zone shows on during the soak
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_a_scheduled_run_hours_away_or_skipped_does_not_block(self) -> None:
        self.run_at(self.world.at(3, 36), skipped=True)
        self.run_at(self.world.at(6, 0))
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)

    def test_an_unreadable_upcoming_list_blocks_the_start(self) -> None:
        self.world.upcoming = None  # the fake raises on iteration
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_a_failed_start_is_never_retried_and_does_not_crash_the_update(self) -> None:
        async def failing(domain, name, data=None, **_kwargs):
            self.world.service_calls.append((domain, name, dict(data or {})))
            raise RuntimeError("controller offline")

        self.hass.services.async_call = failing
        self.world.skip(self.world.at(1))
        self.tick()
        self.tick(self.world.at(3, 45))
        self.tick(self.world.at(4, 0))
        self.assertEqual(len(self.world.starts), 1)
        self.assertEqual(self.coordinator._lockouts["rule-a|evt-skip-1"]["status"], "failed")

    def test_a_schedule_with_two_zones_waits_and_does_not_hold_up_another(self) -> None:
        self.auto_schedules = ["switch.sched_a", "switch.sched_b"]
        self.entry.data["auto_catch_up_schedule_entities"] = list(self.auto_schedules)
        self.world.controller["scheduleRules"][1]["zones"].append({"zoneId": "zone-3", "duration": 60})
        self.world.skip(self.world.at(1), rule="rule-b", event_id="evt-b")
        self.world.skip(self.world.at(1), rule="rule-a", event_id="evt-a")
        self.tick()
        self.assertEqual([call["entity_id"] for call in self.world.starts], ["switch.zone_1"])

    def test_a_schedule_without_a_known_runtime_waits(self) -> None:
        del self.world.controller["scheduleRules"][0]["totalDuration"]
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.reason(), "runtime_unknown")

    def test_the_runtime_is_capped_at_sixty_minutes(self) -> None:
        self.world.controller["scheduleRules"][0]["totalDuration"] = 7200
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts[0]["duration"], 60)

    def test_the_manual_service_shares_the_same_checks(self) -> None:
        self.entry.data["observe_first"] = True
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.reason(), "confirmed_skip")

        async def no_refresh():
            return None

        self.coordinator.async_request_refresh = no_refresh
        self.world.states["switch.zone_2"] = "on"
        with self.assertRaises(ValueError):
            asyncio.run(self.coordinator.async_run_catch_up_now())
        self.assertEqual(self.world.starts, [])
        self.world.states["switch.zone_2"] = "off"
        asyncio.run(self.coordinator.async_run_catch_up_now())
        self.assertEqual(len(self.world.starts), 1)
        with self.assertRaises(ValueError):
            asyncio.run(self.coordinator.async_run_catch_up_now())
        self.assertEqual(len(self.world.starts), 1)


class OneStartAtATimeTests(WateringCase):
    """A start that may still be running holds back every other start."""

    auto_schedules = ["switch.sched_a", "switch.sched_b"]

    def two_schedules_one_zone(self) -> None:
        self.world.controller["scheduleRules"][1]["zones"] = [{"zoneId": "zone-1", "duration": 600}]

    def skip_both(self) -> None:
        self.world.skip(self.world.at(1), rule="rule-a", event_id="evt-a")
        self.world.skip(self.world.at(1), rule="rule-b", event_id="evt-b")

    def test_two_schedules_on_one_zone_water_it_once_while_the_state_lags(self) -> None:
        self.two_schedules_one_zone()
        self.skip_both()
        self.tick()
        self.tick(self.world.at(3, 35))  # zone state and events have not caught up
        self.assertEqual(len(self.world.starts), 1)

    def test_a_second_zone_waits_for_the_first_to_finish(self) -> None:
        self.skip_both()
        self.tick()
        self.tick(self.world.at(3, 35))
        self.assertEqual(len(self.world.starts), 1)
        self.tick(self.world.at(3, 43))  # ten minutes of runtime and two more have passed
        self.assertEqual(len(self.world.starts), 2)

    def test_a_start_whose_answer_was_lost_still_holds_back_the_next(self) -> None:
        self.two_schedules_one_zone()

        async def lost(domain, name, data=None, **_kwargs):
            self.world.service_calls.append((domain, name, dict(data or {})))
            raise TimeoutError("no answer")

        self.hass.services.async_call = lost
        self.skip_both()
        self.tick()
        self.assertEqual(len(self.world.starts), 1)

    def test_the_guard_survives_a_restart(self) -> None:
        self.skip_both()
        self.tick()
        self.coordinator = self.new_coordinator(self.store)
        self.tick(self.world.at(3, 35))
        self.assertEqual(len(self.world.starts), 1)

    def test_two_manual_calls_at_once_start_once(self) -> None:
        self.entry.data["observe_first"] = True
        self.world.skip(self.world.at(1), rule="rule-a", event_id="evt-a")
        self.tick()

        async def slow_executor(func, *args):
            await asyncio.sleep(0)
            return func(*args)

        async def no_refresh():
            return None

        self.hass.async_add_executor_job = slow_executor
        self.coordinator.async_request_refresh = no_refresh

        async def both():
            return await asyncio.gather(
                self.coordinator.async_run_catch_up_now(),
                self.coordinator.async_run_catch_up_now(),
                return_exceptions=True,
            )

        asyncio.run(both())
        self.assertEqual(len(self.world.starts), 1)


class UndatedForecastTests(WateringCase):
    def test_a_forecast_without_dates_does_not_stand_in_for_today(self) -> None:
        self.world.forecast = {
            "current": {"calculatedPrecip": 0},
            "forecast": [{"calculatedPrecip": 0.0}, {"calculatedPrecip": 12}],
        }
        self.world.states["sensor.gauge"] = "1.0"
        self.world.skip(self.world.at(1), observed="1.0", predicted="9.0")
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_an_undated_forecast_holds_the_start_even_when_the_skip_predicted_little(self) -> None:
        self.world.forecast = {
            "current": {"calculatedPrecip": 0},
            "forecast": [{"calculatedPrecip": 12}, {"calculatedPrecip": 0.0}],
        }
        self.world.skip(self.world.at(1), observed="1.0", predicted="1.0")
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(
            self.coordinator._latest_catch_up_decision["reason"], "rain_forecast_undated"
        )

    def test_without_any_forecast_a_small_prediction_still_starts(self) -> None:
        self.world.skip(self.world.at(1), observed="1.0", predicted="1.0")
        self.tick()
        self.assertEqual(len(self.world.starts), 1)


class OwnStartAndUnclearEventsTests(WateringCase):
    def test_a_second_skip_record_after_our_own_start_does_not_water_again(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.world.watering(self.world.at(3, 31), kind="ZONE_STATUS", sub="ZONE_COMPLETED", zone="zone-1")
        self.world.skip(self.world.at(3, 45), event_id="evt-skip-2")
        self.tick(self.world.at(6, 0))
        self.assertEqual(len(self.world.starts), 1)

    def test_a_failed_start_stays_visible_as_failed(self) -> None:
        async def failing(domain, name, data=None, **_kwargs):
            self.world.service_calls.append((domain, name, dict(data or {})))
            raise RuntimeError("controller offline")

        self.hass.services.async_call = failing
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "start_failed")
        self.tick(self.world.at(4, 0))
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "start_failed")

    def test_an_unknown_event_subtype_still_counts_as_watering(self) -> None:
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), sub="SCHEDULE_RUNNING", rule="rule-a")
        self.tick()
        self.assertEqual(self.world.starts, [])

    def test_events_with_no_ids_keep_the_recommendation_and_block_only_the_start(self) -> None:
        self.entry.data["observe_first"] = True
        self.world.skip(self.world.at(1))
        self.world.watering(self.world.at(2), kind="ZONE_STATUS", sub="ZONE_STARTED")
        snapshot = self.tick()
        self.assertNotEqual(self.schedule(snapshot).catch_up_candidate, "not_needed")
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "events_unclear")
        self.assertEqual(self.world.starts, [])


class FirstStartUpTests(WateringCase):
    def test_the_first_start_up_time_is_saved_before_any_start(self) -> None:
        store = FakeStore(None, world=self.world)
        self.coordinator = self.new_coordinator(store)
        self.tick(self.world.at(0, 30))
        self.assertIn("history_since", store.data)

    def test_a_restart_before_the_first_ever_start_keeps_the_first_start_up_time(self) -> None:
        store = FakeStore(None, world=self.world)
        self.coordinator = self.new_coordinator(store)
        self.tick(self.world.at(0, 30))
        self.world.skip(self.world.at(1))
        self.tick(self.world.at(1, 5))
        self.coordinator = self.new_coordinator(store)
        self.tick(self.world.at(3, 30))
        self.assertEqual(len(self.world.starts), 1)


class SavedRecordIsReadBackTests(WateringCase):
    def test_a_write_that_is_only_logged_and_lost_does_not_start(self) -> None:
        self.coordinator = self.new_coordinator(
            FakeStore({"lockouts": {}}, lose_writes=True, world=self.world)
        )
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "start_not_recorded")


class EachOutcomeIsNotifiedTests(WateringCase):
    def setUp(self) -> None:
        super().setUp()
        self.entry.data["enable_persistent_notifications"] = True

    def notices(self) -> list[str]:
        return [
            data["message"]
            for domain, name, data in self.world.service_calls
            if (domain, name) == ("persistent_notification", "create")
        ]

    def test_a_start_after_waiting_is_notified(self) -> None:
        self.world.skip(self.world.at(2))
        self.tick()
        self.assertEqual(len(self.notices()), 1)
        self.tick(self.world.at(4, 1))
        self.assertEqual(len(self.world.starts), 1)
        self.assertEqual(len(self.notices()), 2)
        self.assertIn("executed", self.notices()[-1])
        self.tick(self.world.at(4, 6))
        self.assertEqual(len(self.notices()), 2)

    def test_a_failed_start_after_waiting_is_notified_once(self) -> None:
        real = self.hass.services.async_call

        async def failing(domain, name, data=None, **kwargs):
            if (domain, name) == ("rachio", "start_watering"):
                self.world.service_calls.append((domain, name, dict(data or {})))
                raise RuntimeError("controller offline")
            return await real(domain, name, data, **kwargs)

        self.hass.services.async_call = failing
        self.world.skip(self.world.at(2))
        self.tick()
        self.tick(self.world.at(4, 1))
        self.tick(self.world.at(4, 6))
        messages = self.notices()
        self.assertEqual(len(messages), 2)
        self.assertIn("start_failed", messages[-1])

    def test_a_start_that_could_not_be_saved_after_waiting_is_notified_once(self) -> None:
        self.coordinator = self.new_coordinator(
            FakeStore({"lockouts": {}}, lose_writes=True, world=self.world)
        )
        self.world.skip(self.world.at(2))
        self.tick()
        self.tick(self.world.at(4, 1))
        self.tick(self.world.at(4, 6))
        messages = self.notices()
        self.assertEqual(len(messages), 2)
        self.assertIn("start_not_recorded", messages[-1])


class UnreadableStartRecordTests(WateringCase):
    """A start record with a wrong date holds starts back for a while, not for ever."""

    def seed(self, started_at: str) -> None:
        record = {
            "status": "executed",
            "rule_id": "rule-b",
            "started_at": started_at,
            "decision_at": started_at,
            "runtime_minutes": 10,
        }
        self.coordinator = self.new_coordinator(
            FakeStore({"lockouts": {"old-skip|evt": record}}, world=self.world)
        )

    def blocked_then_free(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(
            self.coordinator._latest_catch_up_decision["reason"], "start_record_unreadable"
        )
        self.tick(self.world.at(3, 50))
        self.assertEqual(len(self.world.starts), 1)

    def test_a_start_dated_in_the_future_lapses(self) -> None:
        self.seed((self.world.now + timedelta(days=400)).isoformat())
        self.blocked_then_free()

    def test_a_start_with_an_unreadable_date_lapses(self) -> None:
        self.seed("not a date")
        self.blocked_then_free()


class RainGaugeAgeTests(WateringCase):
    def test_a_gauge_that_has_not_reported_for_hours_blocks_the_start(self) -> None:
        self.world.gauge_reported = self.world.now - timedelta(hours=10)
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "rain_gauge_stale")

    def test_a_gauge_that_reported_recently_allows_the_start(self) -> None:
        self.world.gauge_reported = self.world.now - timedelta(minutes=5)
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)


if __name__ == "__main__":
    unittest.main()
