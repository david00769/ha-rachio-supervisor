"""Configuration values stay out of diagnostics, attributes and repair text."""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace

import tests.test_supervisor_logic as base  # installs the Home Assistant stubs
import tests.test_watering_safety as ws
import urllib.error
from custom_components.rachio_supervisor.rachio_api import RachioClient
from datetime import timedelta, timezone
from unittest.mock import patch

from custom_components.rachio_supervisor import coordinator as coordinator_module
from custom_components.rachio_supervisor import diagnostics, repairs
from custom_components.rachio_supervisor import sensor as sensor_module

SENTINELS = (
    "SENTINEL-CONTROLLER-ID",
    "SENTINEL-WEBHOOK-URL",
    "SENTINEL-EXTERNAL-ID",
    "sensor.sentinel_rain_gauge",
    "SENTINEL-STATION",
    "SENTINEL-WEBHOOK-ID",
)


def snapshot():
    plain = base.DiagnosticsAndEntityTests._snapshot(None)
    return replace(
        plain,
        controller_id=SENTINELS[0],
        webhook_url=f"https://example.invalid/{SENTINELS[1]}",
        webhook_external_id=SENTINELS[2],
        rain_actuals_entity=SENTINELS[3],
        rain_source_label=SENTINELS[3],
    )


def leaked(value) -> list[str]:
    text = json.dumps(value, default=str)
    return [item for item in SENTINELS if item in text]


class NoConfigurationValuesTests(unittest.TestCase):
    def test_diagnostics_hold_no_configuration_values(self) -> None:
        coordinator = SimpleNamespace(data=snapshot())
        hass = SimpleNamespace(data={base.DOMAIN: {"entry-1": coordinator}})
        entry = SimpleNamespace(
            entry_id="entry-1",
            title="Demo Site",
            data={"cloudhook_url": SENTINELS[1], "webhook_id": SENTINELS[5]},
            options={
                "rain_actuals_entity": SENTINELS[3],
                "weather_underground_station_id": SENTINELS[4],
            },
        )
        payload = asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry))
        self.assertEqual(leaked(payload), [])
        self.assertEqual(payload["snapshot"]["health"], "healthy")

    def test_no_sensor_attribute_holds_a_configuration_value(self) -> None:
        coordinator = SimpleNamespace(
            entry=SimpleNamespace(entry_id="entry-1", title="Demo Site"),
            data=snapshot(),
            _cached_evidence=None,
        )
        for description in sensor_module.DESCRIPTIONS:
            entity = sensor_module.RachioSupervisorSensor(coordinator, description)
            attributes = entity.extra_state_attributes or {}
            self.assertEqual(leaked(attributes), [], description.key)

    def test_webhook_sensor_says_whether_the_webhook_matches(self) -> None:
        for health, expected in (("registered", True), ("missing", False)):
            coordinator = SimpleNamespace(
                entry=SimpleNamespace(entry_id="entry-1", title="Demo Site"),
                data=replace(snapshot(), webhook_health=health),
                _cached_evidence=None,
            )
            description = next(d for d in sensor_module.DESCRIPTIONS if d.key == "webhook_health")
            entity = sensor_module.RachioSupervisorSensor(coordinator, description)
            self.assertIs(entity.extra_state_attributes["webhook_matches_expected"], expected)

    def test_repair_text_holds_no_configuration_values(self) -> None:
        data = snapshot()
        placeholders = repairs._description_placeholders(SimpleNamespace(data=data))
        self.assertEqual(leaked(placeholders), [])

        hass = SimpleNamespace()
        coordinator = object.__new__(coordinator_module.RachioSupervisorCoordinator)
        coordinator.hass = hass
        coordinator.entry = SimpleNamespace(entry_id="entry-1", title="Demo Site")
        coordinator._update_webhook_repair_issue(
            evidence=replace(data, webhook_health="mismatch"),
            linked_entry=SimpleNamespace(entry_id="rachio-1", title="Built-in Rachio"),
            expected_webhook_id=SENTINELS[5],
            expected_cloudhook_url=f"https://{SENTINELS[1]}.example.invalid/hook",
        )
        issue = hass.issue_registry_created[-1]
        self.assertEqual(leaked(issue[2]["translation_placeholders"]), [])
        self.assertEqual(leaked(issue[2]["data"]), [])


class LateSchedulesTests(unittest.TestCase):
    def test_schedules_found_after_a_failed_first_read_get_their_sensors(self) -> None:
        plain = snapshot()
        schedule = plain.schedule_snapshots[0]
        data = SimpleNamespace(value=replace(plain, schedule_snapshots=()))
        listeners = []
        added = []

        class _Coordinator:
            entry = SimpleNamespace(entry_id="entry-1", title="Demo Site")

            @property
            def data(self):
                return data.value

            def async_add_listener(self, callback):
                listeners.append(callback)
                return lambda: None

        coordinator = _Coordinator()
        hass = SimpleNamespace(data={base.DOMAIN: {"entry-1": coordinator}})
        entry = SimpleNamespace(
            entry_id="entry-1", async_on_unload=lambda unsub: None
        )
        asyncio.run(sensor_module.async_setup_entry(hass, entry, added.extend))
        before = {e._attr_unique_id for e in added if hasattr(e, "_schedule_rule_id")}

        data.value = replace(plain, schedule_snapshots=(schedule,))
        for callback in listeners:
            callback()
        callback_ids = [e._attr_unique_id for e in added if hasattr(e, "_schedule_rule_id")]
        for callback in listeners:
            callback()  # a second update must not add them again

        after = [e._attr_unique_id for e in added if hasattr(e, "_schedule_rule_id")]
        self.assertEqual(before, set())
        self.assertEqual(len(callback_ids), 8)
        self.assertEqual(after, callback_ids)
        self.assertEqual(len(set(after)), len(after))


STATION = "KSENTINEL1"
CONTROLLER = "SENTINEL-CTRL-9"
HOOK = "SENTINEL-HOOK-9"
SITE = "SENTINEL-SITE-9"
PRIVATE = (STATION, CONTROLLER, HOOK, SITE)


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, *_a):
        return self.body


class WeatherUndergroundCase(ws.WateringCase):
    """A full set-up that uses a Weather Underground station for rain."""

    observed_age = timedelta(minutes=10)
    observed_key = "obsTimeUtc"

    def setUp(self) -> None:
        super().setUp()
        self.world.controller["id"] = CONTROLLER
        self.entry.entry_id = SITE
        self.entry.data.update(
            {
                "rain_source_mode": "weather_underground_pws",
                "weather_underground_station_id": STATION,
                "weather_underground_api_key": "key",
            }
        )
        linked = self.hass.config_entries.async_get_entry("rachio")
        linked.data["webhook_id"] = HOOK
        self.hass.data = {base.DOMAIN: {SITE: self.coordinator}}
        self.coordinator.entry = self.entry
        patcher = patch.object(
            coordinator_module.urllib.request, "urlopen", self.fake_urlopen
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        original = ws.FakeRachioClient.list_device_webhooks
        ws.FakeRachioClient.list_device_webhooks = lambda _self, _c: [
            {"id": "h", "url": f"https://example.invalid/api/webhook/{HOOK}",
             "externalId": "homeassistant.rachio:x"}
        ]
        self.addCleanup(setattr, ws.FakeRachioClient, "list_device_webhooks", original)

    def fake_urlopen(self, request, timeout=None):
        observation = {"stationID": STATION, "metric": {"precipTotal": 0.0}}
        if self.observed_age is not None:
            when = (self.world.now - self.observed_age).astimezone(timezone.utc)
            observation[self.observed_key] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        return _Response(json.dumps({"observations": [observation]}).encode())


class WeatherUndergroundAgeTests(WeatherUndergroundCase):
    def test_a_recent_observation_allows_the_start(self) -> None:
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(len(self.world.starts), 1)

    def test_a_nine_day_old_observation_does_not_start(self) -> None:
        self.observed_age = timedelta(days=9)
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])
        self.assertEqual(self.coordinator._latest_catch_up_decision["reason"], "rain_gauge_stale")

    def test_an_observation_with_no_time_does_not_start(self) -> None:
        self.observed_age = None
        self.world.skip(self.world.at(1))
        self.tick()
        self.assertEqual(self.world.starts, [])


class NoPrivateIdAnywhereTests(WeatherUndergroundCase):
    def everything(self, snapshot) -> str:
        coordinator = self.coordinator
        coordinator.data = snapshot
        coordinator._cached_evidence = coordinator._cached_evidence
        seen = []
        for description in sensor_module.DESCRIPTIONS:
            entity = sensor_module.RachioSupervisorSensor(coordinator, description)
            seen.append([entity.native_value, entity.extra_state_attributes])
        entry = SimpleNamespace(
            entry_id=SITE, title="Demo Site",
            data={"weather_underground_station_id": STATION}, options={},
        )
        coordinator.data = snapshot
        hass = SimpleNamespace(data={base.DOMAIN: {SITE: coordinator}})
        seen.append(asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry)))
        seen.append(repairs._description_placeholders(coordinator))
        return json.dumps(seen, default=str)

    def test_no_state_attribute_or_diagnostic_holds_a_private_id(self) -> None:
        self.world.skip(self.world.at(1))
        snapshot = self.tick()
        text = self.everything(snapshot)
        self.assertEqual([item for item in PRIVATE if item in text], [])
        self.assertIn("Weather Underground", text)

    def test_a_failed_read_keeps_the_error_but_not_the_address(self) -> None:
        def failing(_self, controller_id, start=None, end=None):
            url = f"https://api.rach.io/1/public/device/{controller_id}/event"
            error = urllib.error.HTTPError(url, 503, "down", None, None)
            with patch.object(
                coordinator_module.urllib.request, "urlopen", side_effect=error
            ):
                RachioClient("token")._http_json(url)

        with patch.object(ws.FakeRachioClient, "list_device_events", failing):
            snapshot = self.tick()
        text = self.everything(snapshot)
        self.assertEqual([item for item in PRIVATE if item in text], [])
        self.assertIn("503", text)


if __name__ == "__main__":
    unittest.main()
