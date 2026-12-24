"""Watering-safety tests that drive the real coordinator update.

A fake Rachio client and fake Home Assistant states stand in for the world; the
tests count `rachio.start_watering` calls, never helper names. Nothing here
reaches Rachio, Home Assistant or a device.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta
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
        return [{"id": "hook", "url": "https://example.invalid/hook",
                 "externalId": WEBHOOK_CONST_ID + "test"}]

    def list_upcoming_runs(self, _controller_id):
        return list(self.world.upcoming)


class World:
    """One controller, two single-zone schedules, a rain gauge and a clock."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 10, 3, 30, tzinfo=SYDNEY)
        self.events: list[dict[str, object]] = []
        self.upcoming: list[dict[str, object]] = []
        self.event_reads = 0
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

    def __init__(self, data=None, *, load_raises=False, save_raises=False, world=None) -> None:
        self.data = data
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
            return SimpleNamespace(state=world.states[entity_id], attributes=attributes)

        linked_entry = SimpleNamespace(
            entry_id="rachio", title="Rachio",
            state=coordinator_module.ConfigEntryState.LOADED, data={"api_key": "key"},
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
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def new_coordinator(self, store) -> RachioSupervisorCoordinator:
        """A fresh coordinator, as after a restart or an options reload."""
        coordinator = RachioSupervisorCoordinator(self.hass, self.entry)
        coordinator.hass = self.hass
        coordinator._store = store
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


if __name__ == "__main__":
    unittest.main()
