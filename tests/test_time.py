"""Tests for Petkit schedule time controls."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import PetkitFountainData
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    CMD_WRITE_DND_SCHEDULE,
    CMD_WRITE_LIGHT_SCHEDULE,
)
from custom_components.petkit_ble.coordinator import PetkitBleCoordinator
from custom_components.petkit_ble.time import TIME_DESCRIPTIONS, PetkitBleTime


def _time_entity(field_name: str, data: PetkitFountainData) -> tuple[PetkitBleTime, MagicMock]:
    description = next(description for description in TIME_DESCRIPTIONS if description.field_name == field_name)
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.async_send_command = AsyncMock(return_value=True)
    coordinator.async_set_schedule_time = AsyncMock(return_value=True)
    coordinator.async_request_refresh = AsyncMock()
    entity = object.__new__(PetkitBleTime)
    entity.coordinator = coordinator
    entity.entity_description = description
    return entity, coordinator


@pytest.mark.asyncio
async def test_ctw3_light_time_uses_locked_coordinator_operation() -> None:
    """The entity delegates CTW3 writes to the coordinator's locked operation."""
    raw = bytes.fromhex("000100000000000005a0ff")
    entity, coordinator = _time_entity(
        "led_on_minutes",
        PetkitFountainData(alias=ALIAS_CTW3, led_schedule_raw=raw, led_schedule=((0, 1440),)),
    )

    await entity.async_set_value(time(0, 30))

    coordinator.async_set_schedule_time.assert_awaited_once_with("led_on_minutes", 30)
    coordinator.async_send_command.assert_not_awaited()
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_ctw3_dnd_end_failure_does_not_refresh() -> None:
    """A failed locked schedule write is not treated as success."""
    raw = bytes.fromhex("00010000000005280168ff")
    entity, coordinator = _time_entity(
        "dnd_end_minutes",
        PetkitFountainData(
            alias=ALIAS_CTW3,
            dnd_schedule_raw=raw,
            dnd_schedule=((1320, 360),),
        ),
    )
    coordinator.async_set_schedule_time = AsyncMock(return_value=False)

    await entity.async_set_value(time(0, 0))

    coordinator.async_set_schedule_time.assert_awaited_once_with("dnd_end_minutes", 0)
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_ctw3_time_write_without_confirmed_schedule_is_blocked() -> None:
    """No schedule write is sent before CMD 215/216 has returned a valid payload."""
    entity, coordinator = _time_entity(
        "led_on_minutes",
        PetkitFountainData(alias=ALIAS_CTW3),
    )
    coordinator.async_set_schedule_time = AsyncMock(return_value=False)

    await entity.async_set_value(time(1, 0))

    coordinator.async_set_schedule_time.assert_awaited_once_with("led_on_minutes", 60)
    coordinator.async_request_refresh.assert_not_awaited()


def _coordinator_for_schedule(data: PetkitFountainData) -> tuple[PetkitBleCoordinator, list[tuple[int, list[int]]]]:
    """Build only the coordinator state needed by the locked schedule method."""
    coordinator = object.__new__(PetkitBleCoordinator)
    coordinator._ble_lock = asyncio.Lock()
    coordinator.data = data
    coordinator._settings_cache = {}
    coordinator._schedule_settings_save = MagicMock()
    coordinator.async_set_updated_data = MagicMock()
    sent: list[tuple[int, list[int]]] = []

    async def send(command: int, payload: list[int]) -> bool:
        await asyncio.sleep(0.01)
        sent.append((command, payload.copy()))
        return True

    coordinator._async_send_command_locked = AsyncMock(side_effect=send)
    return coordinator, sent


@pytest.mark.asyncio
async def test_ctw3_schedule_writes_preserve_each_other_under_lock() -> None:
    """Concurrent start/end writes build the second payload from the first update."""
    raw = bytes.fromhex("000100000000000005a0ff")
    data = PetkitFountainData(
        alias=ALIAS_CTW3,
        led_schedule_raw=raw,
        led_schedule=((0, 1440),),
    )
    coordinator, sent = _coordinator_for_schedule(data)

    start_write, end_write = await asyncio.gather(
        coordinator.async_set_schedule_time("led_on_minutes", 30),
        coordinator.async_set_schedule_time("led_off_minutes", 60),
    )

    assert start_write is True
    assert end_write is True
    assert sent == [
        (CMD_WRITE_LIGHT_SCHEDULE, list(bytes.fromhex("000100000000001e05a0ff"))),
        (CMD_WRITE_LIGHT_SCHEDULE, list(bytes.fromhex("000100000000001e003cff"))),
    ]
    assert data.led_schedule == ((30, 60),)
    assert data.led_on_minutes == 30
    assert data.led_off_minutes == 60


@pytest.mark.asyncio
async def test_ctw3_dnd_end_midnight_uses_day_end_sentinel_in_coordinator() -> None:
    """A CTW3 DND end at midnight is encoded as 1440."""
    raw = bytes.fromhex("00010000000005280168ff")
    data = PetkitFountainData(
        alias=ALIAS_CTW3,
        dnd_schedule_raw=raw,
        dnd_schedule=((1320, 360),),
    )
    coordinator, sent = _coordinator_for_schedule(data)

    assert await coordinator.async_set_schedule_time("dnd_end_minutes", 0)
    assert sent == [
        (CMD_WRITE_DND_SCHEDULE, list(bytes.fromhex("000100000000052805a0ff"))),
    ]
    assert data.dnd_end_minutes == 1440


@pytest.mark.asyncio
async def test_ctw3_zero_slot_schedule_cannot_be_written() -> None:
    """A confirmed empty schedule remains unavailable until slot support is known."""
    data = PetkitFountainData(
        alias=ALIAS_CTW3,
        led_schedule_raw=bytes.fromhex("000000000000"),
        led_schedule=(),
    )
    coordinator, sent = _coordinator_for_schedule(data)

    assert not await coordinator.async_set_schedule_time("led_on_minutes", 30)
    assert sent == []


@pytest.mark.asyncio
async def test_poll_cannot_enter_during_locked_schedule_write() -> None:
    """A poll cannot publish stale data while post-processing is in flight."""
    published_data = PetkitFountainData(
        alias=ALIAS_CTW3,
        led_schedule_raw=bytes.fromhex("000100000000000005a0ff"),
        led_schedule=((0, 1440),),
    )
    coordinator, _sent = _coordinator_for_schedule(published_data)
    coordinator._last_full_poll = None
    coordinator._alias = ALIAS_CTW3
    coordinator._secret = bytes(8)
    coordinator._mode_cache = 1
    coordinator._name = "test"
    coordinator._address = "AA:BB:CC:DD:EE:FF"
    coordinator._mode_store = MagicMock()
    coordinator._config_entry = MagicMock()
    coordinator._settings_cache = {}
    coordinator._warned_no_config = False
    coordinator._prev_raw_state = b""
    coordinator._reconcile_settings = MagicMock()
    coordinator.hass = MagicMock()

    polled_data = PetkitFountainData(
        alias=ALIAS_CTW3,
        led_schedule_raw=bytes.fromhex("000100000000000005a0ff"),
        led_schedule=((0, 1440),),
        led_on_minutes=0,
        led_off_minutes=1440,
    )
    client = MagicMock()
    client.async_poll = AsyncMock(return_value=polled_data)
    coordinator._get_ble_client = AsyncMock(return_value=client)

    post_processing_started = asyncio.Event()
    allow_post_processing = asyncio.Event()

    async def blocked_post_processing(data: PetkitFountainData) -> None:
        post_processing_started.set()
        await allow_post_processing.wait()

    coordinator._track_drink_event = AsyncMock(side_effect=blocked_post_processing)
    coordinator._clean_state = SimpleNamespace(last_cleaned_iso=datetime.now(UTC).isoformat())

    async def poll_and_publish() -> None:
        coordinator.async_set_updated_data(await coordinator._async_update_data())

    poll_task = asyncio.create_task(poll_and_publish())
    await post_processing_started.wait()
    write_task = asyncio.create_task(coordinator.async_set_schedule_time("led_on_minutes", 30))
    await asyncio.sleep(0)
    assert not write_task.done()

    allow_post_processing.set()
    await asyncio.gather(poll_task, write_task)

    assert coordinator.data.led_on_minutes == 30
    assert coordinator.data.led_schedule == ((30, 1440),)
