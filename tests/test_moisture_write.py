"""Moisture write-back: one set of rules, the value Rachio expects, working services.

Nothing here reaches Rachio or Home Assistant; a fake client counts writes.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import tests.test_supervisor_logic as base  # installs the Home Assistant stubs

from custom_components.rachio_supervisor import coordinator as coordinator_module
from custom_components.rachio_supervisor.rachio_api import RachioClient, RachioClientError

integration_init = base.integration_init
DOMAIN = base.DOMAIN


def snapshot(**changes):
    schedule = base.BulkMoistureServiceTests._schedule(
        None,
        rule_id="one",
        name="Dry schedule",
        recommended_action="write_moisture_now",
        review_state="pending_review",
        write_value="13",
    )
    return replace(
        schedule,
        auto_moisture_write_enabled=True,
        auto_moisture_write_status="eligible",
        **changes,
    )


class Garden:
    """A coordinator, a hass and a fake client that counts writes."""

    def __init__(self, schedule, *, client_raises=False) -> None:
        self.writes: list[tuple[str, float]] = []
        self.records: list[dict[str, object]] = []
        garden = self

        class _Client:
            def __init__(self, _token: str) -> None:
                pass

            def set_zone_moisture_percent(self, zone_id: str, value: float) -> None:
                if client_raises:
                    raise RachioClientError("PUT failed")
                garden.writes.append((zone_id, value))

        async def _executor(func, *args):
            return func(*args)

        async def _refresh() -> None:
            return None

        self.client = _Client
        self.coordinator = SimpleNamespace(
            data=SimpleNamespace(
                site_name="Demo Site",
                rachio_config_entry_id="entry-1",
                schedule_snapshots=(schedule,),
            ),
            entry=SimpleNamespace(data={"allow_moisture_write_back": True}, options={}),
            record_moisture_write=lambda **kwargs: self.records.append(kwargs),
            async_request_refresh=_refresh,
        )
        self.hass = SimpleNamespace(
            data={DOMAIN: {"entry-1": self.coordinator}},
            config_entries=SimpleNamespace(
                async_get_entry=lambda _id: SimpleNamespace(data={"api_key": "token"})
            ),
            async_add_executor_job=_executor,
        )

    def call(self, handler):
        with patch.object(integration_init, "RachioClient", self.client):
            asyncio.run(handler(self.hass, SimpleNamespace(data={"schedule_entity_id": "switch.one"})))


class OneSetOfRulesTests(unittest.TestCase):
    def manual_writes(self, schedule) -> int:
        garden = Garden(schedule)
        try:
            garden.call(integration_init._async_handle_write_moisture_now)
        except integration_init.HomeAssistantError:
            pass
        return len(garden.writes)

    def bulk_writes(self, schedule) -> int:
        garden = Garden(schedule)
        try:
            garden.call(integration_init._async_handle_write_recommended_moisture_now)
        except integration_init.HomeAssistantError:
            pass
        return len(garden.writes)

    def auto_writes(self, schedule) -> int:
        garden = Garden(schedule)
        coordinator = object.__new__(coordinator_module.RachioSupervisorCoordinator)
        coordinator.hass = garden.hass
        coordinator._last_moisture_write_status = "none"
        coordinator._last_moisture_write_at = None
        coordinator._last_moisture_write_schedule = None
        coordinator._last_moisture_write_value = None
        coordinator._auto_moisture_write_lockouts = {}
        coordinator._moisture_write_status_by_rule = {}
        with patch.object(coordinator_module, "RachioClient", garden.client):
            asyncio.run(coordinator._async_execute_auto_moisture_writes(
                linked_entry=SimpleNamespace(), api_key="token", schedules=(schedule,),
                current=datetime.fromisoformat("2026-05-10T08:00:00"),
            ))
        return len(garden.writes)

    def test_a_value_that_needs_calibration_is_never_written_by_any_route(self) -> None:
        schedule = snapshot(moisture_quality_flags=("boundary_value_needs_calibration",))
        self.assertEqual(
            (self.manual_writes(schedule), self.bulk_writes(schedule), self.auto_writes(schedule)),
            (0, 0, 0),
        )

    def test_a_good_value_is_written_by_every_route(self) -> None:
        schedule = snapshot()
        self.assertEqual(
            (self.manual_writes(schedule), self.bulk_writes(schedule), self.auto_writes(schedule)),
            (1, 1, 1),
        )

    def test_a_different_value_inside_a_day_is_not_written_again_automatically(self) -> None:
        garden = Garden(snapshot())
        coordinator = object.__new__(coordinator_module.RachioSupervisorCoordinator)
        coordinator.hass = garden.hass
        coordinator._last_moisture_write_status = "none"
        coordinator._last_moisture_write_at = None
        coordinator._last_moisture_write_schedule = None
        coordinator._last_moisture_write_value = None
        coordinator._auto_moisture_write_lockouts = {}
        coordinator._moisture_write_status_by_rule = {}
        first = datetime.fromisoformat("2026-05-10T08:00:00")
        with patch.object(coordinator_module, "RachioClient", garden.client):
            for hours, value in ((0, "13"), (2, "40")):
                asyncio.run(coordinator._async_execute_auto_moisture_writes(
                    linked_entry=SimpleNamespace(), api_key="token",
                    schedules=(snapshot(write_value=value),), current=first + timedelta(hours=hours),
                ))
        self.assertEqual(len(garden.writes), 1)


class RachioReceivesAFractionTests(unittest.TestCase):
    def test_a_percentage_is_sent_as_a_fraction_of_one(self) -> None:
        sent = []

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return b""

        def fake_urlopen(request, timeout=None):
            sent.append(json.loads(request.data))
            return _Response()

        with patch("urllib.request.urlopen", fake_urlopen):
            RachioClient("token").set_zone_moisture_percent("zone-1", 24.0)
        self.assertEqual(sent, [{"id": "zone-1", "percent": 0.24}])


class RachioClientFailureTests(unittest.TestCase):
    def call_with(self, outcome):
        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return outcome if isinstance(outcome, bytes) else b""

        def fake_urlopen(request, timeout=None):
            if isinstance(outcome, BaseException):
                raise outcome
            return _Response()

        with patch("urllib.request.urlopen", fake_urlopen):
            return RachioClient("token").get_person_info()

    def test_a_timeout_is_a_client_error(self) -> None:
        with self.assertRaises(RachioClientError):
            self.call_with(TimeoutError("timed out"))

    def test_a_dropped_connection_is_a_client_error(self) -> None:
        with self.assertRaises(RachioClientError):
            self.call_with(ConnectionResetError("reset"))

    def test_an_answer_that_is_not_json_is_a_client_error(self) -> None:
        with self.assertRaises(RachioClientError):
            self.call_with(b"<html>gateway</html>")


class WriteServicesTests(unittest.TestCase):
    def registered(self, garden):
        handlers = {}

        class _Services:
            def has_service(self, *_a):
                return False

            def async_register(self, domain, service, handler, schema=None):
                handlers[service] = handler

        garden.hass.services = _Services()
        integration_init._async_register_services(garden.hass)
        return handlers

    def test_the_write_services_work_when_home_assistant_calls_them(self) -> None:
        garden = Garden(snapshot())
        handlers = self.registered(garden)
        call = SimpleNamespace(data={"schedule_entity_id": "switch.one"})
        with patch.object(integration_init, "RachioClient", garden.client):
            asyncio.run(handlers["write_moisture_now"](call))
            asyncio.run(handlers["write_recommended_moisture_now"](SimpleNamespace(data={})))
        self.assertEqual(len(garden.writes), 2)

    def test_a_failed_rachio_call_becomes_a_service_error(self) -> None:
        garden = Garden(snapshot(), client_raises=True)
        handlers = self.registered(garden)
        call = SimpleNamespace(data={"schedule_entity_id": "switch.one"})
        with patch.object(integration_init, "RachioClient", garden.client):
            with self.assertRaises(integration_init.HomeAssistantError):
                asyncio.run(handlers["write_moisture_now"](call))
            with self.assertRaises(integration_init.HomeAssistantError):
                asyncio.run(handlers["write_recommended_moisture_now"](SimpleNamespace(data={})))


if __name__ == "__main__":
    unittest.main()
