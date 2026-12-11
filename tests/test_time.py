"""Tests for Petkit schedule time controls."""

from __future__ import annotations

from datetime import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import PetkitFountainData
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    CMD_WRITE_DND_SCHEDULE,
    CMD_WRITE_LIGHT_SCHEDULE,
)
from custom_components.petkit_ble.time import TIME_DESCRIPTIONS, PetkitBleTime


def _time_entity(field_name: str, data: PetkitFountainData) -> tuple[PetkitBleTime, MagicMock]:
    description = next(description for description in TIME_DESCRIPTIONS if description.field_name == field_name)
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.async_send_command = AsyncMock(return_value=True)
    coordinator.async_request_refresh = AsyncMock()
    entity = object.__new__(PetkitBleTime)
    entity.coordinator = coordinator
    entity.entity_description = description
    return entity, coordinator


@pytest.mark.asyncio
async def test_ctw3_light_time_uses_extended_write_and_preserves_raw_schedule() -> None:
    """Changing CTW3 light start time writes CMD 225 with the original end byte."""
    raw = bytes.fromhex("000100000000000005a0ff")
    entity, coordinator = _time_entity(
        "led_on_minutes",
        PetkitFountainData(alias=ALIAS_CTW3, led_schedule_raw=raw, led_schedule=((0, 1440),)),
    )

    await entity.async_set_value(time(0, 30))

    coordinator.async_send_command.assert_awaited_once_with(
        CMD_WRITE_LIGHT_SCHEDULE,
        list(bytes.fromhex("000100000000001e05a0ff")),
    )
    coordinator.apply_setting_optimistic.assert_called_once_with("led_on_minutes", 30)


@pytest.mark.asyncio
async def test_ctw3_dnd_end_midnight_uses_day_end_sentinel() -> None:
    """A midnight end writes 1440, matching the CTW3 schedule response format."""
    raw = bytes.fromhex("00010000000005280168ff")
    entity, coordinator = _time_entity(
        "dnd_end_minutes",
        PetkitFountainData(
            alias=ALIAS_CTW3,
            dnd_schedule_raw=raw,
            dnd_schedule=((1320, 360),),
        ),
    )

    await entity.async_set_value(time(0, 0))

    coordinator.async_send_command.assert_awaited_once_with(
        CMD_WRITE_DND_SCHEDULE,
        list(bytes.fromhex("000100000000052805a0ff")),
    )
    coordinator.apply_setting_optimistic.assert_called_once_with("dnd_end_minutes", 1440)


@pytest.mark.asyncio
async def test_ctw3_time_write_without_confirmed_schedule_is_blocked() -> None:
    """No schedule write is sent before CMD 215/216 has returned a valid payload."""
    entity, coordinator = _time_entity(
        "led_on_minutes",
        PetkitFountainData(alias=ALIAS_CTW3),
    )

    await entity.async_set_value(time(1, 0))

    coordinator.async_send_command.assert_not_awaited()
    coordinator.apply_setting_optimistic.assert_not_called()
