"""Tests for entity support filtering per device model (Issue #118)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.petkit_ble.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
)
from custom_components.petkit_ble.ble_client import PetkitFountainData
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    ALIAS_W4X,
    ALIAS_W4XUVC,
    CONF_ADDRESS,
    CONF_MODEL,
    CONF_NAME,
)
from custom_components.petkit_ble.number import NUMBER_DESCRIPTIONS
from custom_components.petkit_ble.sensor import SENSOR_DESCRIPTIONS
from custom_components.petkit_ble.sensor import async_setup_entry as async_setup_sensor
from custom_components.petkit_ble.switch import async_setup_entry as async_setup_switch
from custom_components.petkit_ble.time import TIME_DESCRIPTIONS


@pytest.mark.asyncio
async def test_w4x_entity_setup() -> None:
    """Verify that W4X setup filters out unsupported entities (Issue #118)."""
    data = PetkitFountainData(alias=ALIAS_W4X)

    # Sensors
    supported_sensors = [d.key for d in SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "battery_percent" not in supported_sensors
    assert "battery_voltage_mv" not in supported_sensors
    assert "drink_count" not in supported_sensors
    assert "state_tail_hex" not in supported_sensors
    assert "filter_percent" in supported_sensors

    # Binary sensors
    supported_binary = [d.key for d in BINARY_SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "pet_detected" not in supported_binary
    assert "on_ac_power" not in supported_binary
    assert "low_battery" not in supported_binary
    assert "suspended" not in supported_binary
    assert "uvc_active" not in supported_binary
    assert "pump_running" in supported_binary

    # Numbers
    supported_numbers = [d.key for d in NUMBER_DESCRIPTIONS if d.supported_fn(data)]
    assert "battery_work_seconds" not in supported_numbers
    assert "battery_sleep_seconds" not in supported_numbers
    assert "smart_work_minutes" in supported_numbers

    # Times
    supported_times = [d.key for d in TIME_DESCRIPTIONS if d.supported_fn(data)]
    assert "led_on_time" in supported_times


@pytest.mark.asyncio
async def test_w4xuvc_entity_setup() -> None:
    """Verify that W4XUVC setup excludes battery/CTW3 entities."""
    data = PetkitFountainData(alias=ALIAS_W4XUVC)

    supported_binary = [d.key for d in BINARY_SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "uvc_active" not in supported_binary
    assert "pet_detected" not in supported_binary
    assert "on_ac_power" not in supported_binary
    assert "low_battery" not in supported_binary
    supported_sensors = [d.key for d in SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "module_status" not in supported_sensors


def test_daily_sensors_require_daily_counter_payload() -> None:
    """Daily-derived sensors stay unavailable for legacy 12-byte state frames."""
    daily_keys = {
        "pump_runtime_today",
        "water_purified_today",
        "energy_today",
        "energy_today_wh",
    }
    descriptions = {description.key: description for description in SENSOR_DESCRIPTIONS}
    legacy_data = PetkitFountainData(alias=ALIAS_W4X, raw_state=bytes(12))
    extended_data = PetkitFountainData(alias=ALIAS_W4X, raw_state=bytes(16))
    ctw3_data = PetkitFountainData(alias=ALIAS_CTW3, raw_state=bytes(26))

    for key in daily_keys:
        assert descriptions[key].available_fn(legacy_data) is False
        assert descriptions[key].available_fn(extended_data) is True
        assert descriptions[key].available_fn(ctw3_data) is True


@pytest.mark.asyncio
async def test_ctw3_entity_setup() -> None:
    """Verify CTW3 setup includes extended schedule entities when their reads work."""
    data = PetkitFountainData(alias=ALIAS_CTW3)

    supported_sensors = [d.key for d in SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "battery_percent" in supported_sensors
    assert "drink_count" in supported_sensors

    supported_binary = [d.key for d in BINARY_SENSOR_DESCRIPTIONS if d.supported_fn(data)]
    assert "pet_detected" in supported_binary
    assert "on_ac_power" in supported_binary
    assert "uvc_active" in supported_binary

    uvc_description = next(description for description in BINARY_SENSOR_DESCRIPTIONS if description.key == "uvc_active")
    module_description = next(description for description in SENSOR_DESCRIPTIONS if description.key == "module_status")
    assert uvc_description.available_fn(data) is False
    assert module_description.available_fn(data) is False

    data.module_status = 0
    assert uvc_description.available_fn(data) is True
    assert uvc_description.value_fn(data) is False
    assert module_description.available_fn(data) is True
    assert module_description.value_fn(data) == 0

    data.module_status = 1
    assert uvc_description.value_fn(data) is True

    data.module_status = 2
    assert uvc_description.value_fn(data) is False

    supported_numbers = [d.key for d in NUMBER_DESCRIPTIONS if d.supported_fn(data)]
    assert "battery_work_seconds" in supported_numbers

    supported_times = [d.key for d in TIME_DESCRIPTIONS if d.supported_fn(data)]
    assert len(supported_times) == 4
    assert all(not description.available_fn(data) for description in TIME_DESCRIPTIONS)

    data.led_schedule_raw = bytes.fromhex("000000000000")
    data.dnd_schedule_raw = bytes.fromhex("000000000000")
    data.led_schedule = ((0, 1440),)
    data.dnd_schedule = ((1320, 360),)
    assert all(description.available_fn(data) for description in TIME_DESCRIPTIONS)

    data.led_schedule = ()
    data.dnd_schedule = ()
    assert all(not description.available_fn(data) for description in TIME_DESCRIPTIONS)


@pytest.mark.asyncio
async def test_inductive_switches_are_ctw3_only() -> None:
    """Only CTW3 should expose its smart- and battery-mode detection switches."""
    for alias, expected in (
        (ALIAS_CTW3, {"smart_inductive_switch", "battery_inductive_switch"}),
        (ALIAS_W4X, set()),
    ):
        hass = MagicMock()
        config_entry = MagicMock()
        config_entry.data = {
            CONF_MODEL: alias,
            CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
            CONF_NAME: "Petkit",
        }
        coordinator = MagicMock()
        coordinator.hass = hass
        coordinator.config_entry = config_entry
        coordinator.data = PetkitFountainData(alias=alias)
        config_entry.runtime_data = coordinator

        added_switches = []
        await async_setup_switch(hass, config_entry, added_switches.extend)

        keys = {entity.entity_description.key for entity in added_switches}
        assert keys & {"smart_inductive_switch", "battery_inductive_switch"} == expected


@pytest.mark.asyncio
async def test_async_setup_entry_w4x() -> None:
    """Test async_setup_entry for W4X to confirm entities added to HA."""
    hass = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {CONF_MODEL: ALIAS_W4X, CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_NAME: "Petkit_W4X"}

    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.config_entry = config_entry
    coordinator.data = PetkitFountainData(alias=ALIAS_W4X)
    config_entry.runtime_data = coordinator

    added_sensors = []

    def mock_add_entities(entities):
        added_sensors.extend(entities)

    await async_setup_sensor(hass, config_entry, mock_add_entities)
    added_keys = [e.entity_description.key for e in added_sensors]
    assert "battery_percent" not in added_keys
    assert "drink_count" not in added_keys
    assert "filter_percent" in added_keys
