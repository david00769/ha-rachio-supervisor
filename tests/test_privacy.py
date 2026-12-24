"""Configuration values stay out of diagnostics, attributes and repair text."""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace

import tests.test_supervisor_logic as base  # installs the Home Assistant stubs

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


if __name__ == "__main__":
    unittest.main()
