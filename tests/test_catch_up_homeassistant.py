"""Offline checks of the catch-up start against an installed Home Assistant.

The real Store writes real files in a temporary folder and a fake `rachio`
service stands in for the controller. No API call, no device, no watering.
Run it like tests.test_reporting_homeassistant (Python 3.14, own process).
"""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from homeassistant.core import HomeAssistant

from custom_components.rachio_supervisor import coordinator as coordinator_module
from custom_components.rachio_supervisor.coordinator import (
    CatchUpBlocked,
    RachioSupervisorCoordinator,
    _lockout_store,
)

NOW = datetime(2026, 11, 9, 16, 30, tzinfo=timezone.utc)
DECISION = {
    "status": "confirmed",
    "reason": "confirmed_skip",
    "rule_id": "rule-a",
    "skip_event_ms": 1,
    "schedule_name": "Schedule A",
    "zone_label": "Zone 1",
    "zone_entity_id": "switch.zone_1",
    "runtime_minutes": 10,
    "decision_key": "rule-a|evt-1",
}


class RealStoreStartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        self.calls = []

        async def start_watering(call):
            self.calls.append(dict(call.data))

        self.hass.services.async_register("rachio", "start_watering", start_watering)
        self.coordinator = object.__new__(RachioSupervisorCoordinator)
        self.coordinator.hass = self.hass
        self.coordinator.entry = SimpleNamespace(entry_id="synthetic-entry")
        self.coordinator._lockouts = {}
        self.coordinator._history_since = None
        self.coordinator._lockouts_loaded = True
        self.coordinator._store = _lockout_store(self.hass, "synthetic-entry")
        self.coordinator._latest_catch_up_decision = {}

        async def no_block(_decision):
            return None

        self.coordinator._async_fresh_block_reason = no_block

    async def asyncTearDown(self):
        await self.hass.async_stop()
        self.temp.cleanup()

    async def test_one_start_is_saved_to_disk_before_the_service_call(self):
        await self.coordinator._async_execute_catch_up_decision(
            dict(DECISION), current=NOW, source="test"
        )
        self.assertEqual(self.calls, [{"entity_id": "switch.zone_1", "duration": 10}])
        saved = await _lockout_store(self.hass, "synthetic-entry").async_load()
        record = saved["lockouts"]["rule-a|evt-1"]
        self.assertEqual(record["runtime_minutes"], 10)
        self.assertEqual(record["rule_id"], "rule-a")

    async def test_a_write_that_cannot_reach_the_disk_means_no_start(self):
        # A storage folder that cannot be written: Home Assistant logs the
        # failed write and does not raise, so only the read-back can notice.
        storage = Path(self.temp.name, ".storage")
        storage.mkdir()
        storage.chmod(0o500)
        try:
            with self.assertLogs(level="ERROR"):
                with self.assertRaises(CatchUpBlocked) as caught:
                    await self.coordinator._async_execute_catch_up_decision(
                        dict(DECISION), current=NOW, source="test"
                    )
        finally:
            storage.chmod(0o700)
        self.assertEqual(caught.exception.reason, "start_not_recorded")
        self.assertEqual(self.calls, [])

    async def test_a_corrupt_file_loads_as_empty_and_moves_history_forward(self):
        storage = Path(self.temp.name, ".storage")
        storage.mkdir()
        (storage / "rachio_supervisor.synthetic-entry.catch_up_lockouts").write_text("{broken")
        self.coordinator._lockouts_loaded = False
        await self.coordinator._async_load_lockouts(NOW)
        self.assertEqual(self.coordinator._history_since, NOW)
        self.assertEqual(self.coordinator._lockouts, {})


if __name__ == "__main__":
    unittest.main()
