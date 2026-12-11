"""Time platform for Petkit BLE (LED and DND schedules)."""

from __future__ import annotations

import datetime
import logging
from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.time import ENTITY_ID_FORMAT, TimeEntity, TimeEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .ble_client import PetkitFountainData
from .const import (
    CMD_WRITE_DND_SCHEDULE,
    CMD_WRITE_LIGHT_SCHEDULE,
    CMD_WRITE_SETTINGS,
    CONF_MODEL,
)
from .coordinator import PetkitBleCoordinator
from .entity import PetkitBleEntity
from .protocol import (
    build_full_settings_payload,
    parse_extended_schedule_payload,
    update_extended_schedule_payload,
)

_LOGGER = logging.getLogger(__name__)


def _minutes_to_time(minutes: int) -> datetime.time:
    """Convert minutes-from-midnight to a time object."""
    safe = minutes % 1440
    return datetime.time(safe // 60, safe % 60)


def _time_to_minutes(t: datetime.time) -> int:
    """Convert a time object to minutes-from-midnight."""
    return t.hour * 60 + t.minute


@dataclass(frozen=True, kw_only=True)
class PetkitTimeDescription(TimeEntityDescription):
    """Time description with value extractor and setter field name."""

    value_fn: Callable[[PetkitFountainData], int]
    field_name: str
    supported_fn: Callable[[PetkitFountainData], bool] = lambda _: True
    available_fn: Callable[[PetkitFountainData], bool] = lambda _: True


TIME_DESCRIPTIONS: tuple[PetkitTimeDescription, ...] = (
    PetkitTimeDescription(
        key="led_on_time",
        translation_key="led_on_time",
        value_fn=lambda d: d.led_on_minutes,
        field_name="led_on_minutes",
        supported_fn=lambda _: True,
        available_fn=lambda d: not d.is_ctw3 or bool(d.led_schedule_raw),
    ),
    PetkitTimeDescription(
        key="led_off_time",
        translation_key="led_off_time",
        value_fn=lambda d: d.led_off_minutes,
        field_name="led_off_minutes",
        supported_fn=lambda _: True,
        available_fn=lambda d: not d.is_ctw3 or bool(d.led_schedule_raw),
    ),
    PetkitTimeDescription(
        key="dnd_start_time",
        translation_key="dnd_start_time",
        value_fn=lambda d: d.dnd_start_minutes,
        field_name="dnd_start_minutes",
        supported_fn=lambda _: True,
        available_fn=lambda d: not d.is_ctw3 or bool(d.dnd_schedule_raw),
    ),
    PetkitTimeDescription(
        key="dnd_end_time",
        translation_key="dnd_end_time",
        value_fn=lambda d: d.dnd_end_minutes,
        field_name="dnd_end_minutes",
        supported_fn=lambda _: True,
        available_fn=lambda d: not d.is_ctw3 or bool(d.dnd_schedule_raw),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Petkit BLE time entities from a config entry."""
    coordinator: PetkitBleCoordinator = config_entry.runtime_data
    data = coordinator.data or PetkitFountainData(alias=config_entry.data.get(CONF_MODEL, ""))
    async_add_entities(PetkitBleTime(coordinator, desc) for desc in TIME_DESCRIPTIONS if desc.supported_fn(data))


class PetkitBleTime(PetkitBleEntity, TimeEntity):
    """A time entity for Petkit fountain schedule settings."""

    entity_description: PetkitTimeDescription

    def __init__(
        self,
        coordinator: PetkitBleCoordinator,
        description: PetkitTimeDescription,
    ) -> None:
        """Initialise the time entity."""
        super().__init__(coordinator, description.key, ENTITY_ID_FORMAT)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return True only when data is present and the device supports this entity."""
        if not super().available:
            return False
        return self.entity_description.available_fn(self.coordinator.data)

    @property
    def native_value(self) -> datetime.time | None:
        """Return the current time value."""
        if self.coordinator.data is None:
            return None
        minutes = self.entity_description.value_fn(self.coordinator.data)
        return _minutes_to_time(minutes)

    async def async_set_value(self, value: datetime.time) -> None:
        """Set a time via CMD 221 or a CTW3 extended schedule command."""
        data = self.coordinator.data
        if data is None:
            return
        minutes = _time_to_minutes(value)
        command = CMD_WRITE_SETTINGS
        if data.is_ctw3:
            field_name = self.entity_description.field_name
            raw_schedule = data.led_schedule_raw if field_name.startswith("led_") else data.dnd_schedule_raw
            if not raw_schedule:
                _LOGGER.warning(
                    "Cannot set %s because CTW3 schedule read support is not confirmed",
                    self.entity_description.key,
                )
                return

            is_end = field_name.endswith("_off_minutes") or field_name == "dnd_end_minutes"
            encoded_minutes = 1440 if is_end and minutes == 0 else minutes
            payload = update_extended_schedule_payload(
                raw_schedule,
                start_minutes=None if is_end else encoded_minutes,
                end_minutes=encoded_minutes if is_end else None,
            )
            command = CMD_WRITE_LIGHT_SCHEDULE if field_name.startswith("led_") else CMD_WRITE_DND_SCHEDULE
        else:
            payload = build_full_settings_payload(data, **{self.entity_description.field_name: minutes})
        if payload is None:
            _LOGGER.warning("Skipping CMD 221 write because CTW3 detection settings are unknown")
            return
        success = await self.coordinator.async_send_command(command, payload)
        if success:
            if data.is_ctw3:
                _config, slots = parse_extended_schedule_payload(bytes(payload))
                if self.entity_description.field_name.startswith("led_"):
                    data.led_schedule_raw = bytes(payload)
                    data.led_schedule = slots
                else:
                    data.dnd_schedule_raw = bytes(payload)
                    data.dnd_schedule = slots
            self.coordinator.apply_setting_optimistic(
                self.entity_description.field_name,
                encoded_minutes if data.is_ctw3 else minutes,
            )
            await self.coordinator.async_request_refresh()
        else:
            _LOGGER.error("Failed to set %s", self.entity_description.key)
