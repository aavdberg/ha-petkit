"""Payload builders and decoders for the Petkit BLE protocol."""

from __future__ import annotations

import re
import struct
from datetime import datetime
from typing import TYPE_CHECKING

from .const import CTW3_ALIASES, DEFAULT_TIME_SYNC_OFFSET, PETKIT_EPOCH_OFFSET

if TYPE_CHECKING:
    from .ble_client import PetkitFountainData

_EXTENDED_SCHEDULE_HEADER_LEN = 6
_EXTENDED_SCHEDULE_SLOT_LEN = 5


def parse_extended_schedule_payload(payload: bytes) -> tuple[int, tuple[tuple[int, int], ...]]:
    """Parse a CMD 215/216 extended schedule response."""
    if len(payload) < _EXTENDED_SCHEDULE_HEADER_LEN:
        raise ValueError(f"schedule payload is too short ({len(payload)} bytes)")

    config = payload[0]
    slot_count = payload[1]
    expected_length = _EXTENDED_SCHEDULE_HEADER_LEN + slot_count * _EXTENDED_SCHEDULE_SLOT_LEN
    if len(payload) != expected_length:
        raise ValueError(
            f"schedule payload length {len(payload)} does not match slot count "
            f"{slot_count} (expected {expected_length})"
        )

    slots: list[tuple[int, int]] = []
    for index in range(slot_count):
        offset = _EXTENDED_SCHEDULE_HEADER_LEN + index * _EXTENDED_SCHEDULE_SLOT_LEN
        start_minutes = int.from_bytes(payload[offset : offset + 2], "big")
        end_minutes = int.from_bytes(payload[offset + 2 : offset + 4], "big")
        if start_minutes >= 1440 or end_minutes > 1440:
            raise ValueError(f"slot {index} has out-of-range minutes ({start_minutes}, {end_minutes})")
        slots.append((start_minutes, end_minutes))

    return config, tuple(slots)


def update_extended_schedule_payload(
    payload: bytes,
    *,
    slot_index: int = 0,
    start_minutes: int | None = None,
    end_minutes: int | None = None,
) -> list[int]:
    """Update one schedule slot while preserving all header/reserved bytes."""
    _config, slots = parse_extended_schedule_payload(payload)
    if slot_index >= len(slots):
        raise ValueError(f"schedule slot {slot_index} is not present")
    if start_minutes is not None and not 0 <= start_minutes < 1440:
        raise ValueError(f"start_minutes must be 0-1439, got {start_minutes}")
    if end_minutes is not None and not 0 <= end_minutes <= 1440:
        raise ValueError(f"end_minutes must be 0-1440, got {end_minutes}")

    updated = bytearray(payload)
    offset = _EXTENDED_SCHEDULE_HEADER_LEN + slot_index * _EXTENDED_SCHEDULE_SLOT_LEN
    if start_minutes is not None:
        updated[offset : offset + 2] = start_minutes.to_bytes(2, "big")
    if end_minutes is not None:
        updated[offset + 2 : offset + 4] = end_minutes.to_bytes(2, "big")
    return list(updated)


def build_time_sync_payload(
    now: datetime | None = None,
    time_sync_offset: int = DEFAULT_TIME_SYNC_OFFSET,
) -> list[int]:
    """Build the 6-byte payload for CMD 84 (set device time).

    Layout: [0, sec>>24, sec>>16, sec>>8, sec, tz]
    where sec = seconds since the Petkit epoch (2000-01-01 UTC), plus an
    optional per-device correction, and tz = local UTC offset in whole hours
    + 12 (see docs/W5_BLE_PROTOCOL.md).

    The device evaluates its DND and LED schedules in local time, so the
    offset must match the user's timezone (including DST). ``now`` should be
    a timezone-aware datetime in the Home Assistant timezone; if omitted,
    the system local timezone is used. ``time_sync_offset`` applies an
    additional device-specific clock correction in seconds.
    """
    if now is None:
        now = datetime.now().astimezone()
    elif now.tzinfo is None:
        now = now.astimezone()
    offset = now.utcoffset()
    offset_seconds = int(offset.total_seconds()) if offset is not None else 0
    offset_hours = round(offset_seconds / 3600)
    fractional_offset = offset_seconds - offset_hours * 3600
    sec = int(now.timestamp()) - PETKIT_EPOCH_OFFSET + time_sync_offset + fractional_offset
    # Valid real-world offsets are UTC-12 .. UTC+14 -> 0 .. 26
    tz_byte = max(0, min(26, offset_hours + 12))
    return [
        0,
        (sec >> 24) & 0xFF,
        (sec >> 16) & 0xFF,
        (sec >> 8) & 0xFF,
        sec & 0xFF,
        tz_byte,
    ]


def parse_device_id(payload: bytes) -> int:
    """Read the 8-byte device id from a CMD 213 response (big-endian).

    Must use the same byte order as ``build_init_payload`` so a device's id
    round-trips when re-pairing an already-bound device (issue #75). Returns 0
    (uninitialised) when the payload is too short.
    """
    if len(payload) < 8:
        return 0
    return int.from_bytes(payload[:8], "big")


class DeviceReplyMissing(ValueError):
    """The device gave no usable reply, so its state is UNKNOWN -- not "no"."""


class AuthenticationRejected(RuntimeError):
    """The device replied to CMD 86 but rejected the supplied secret."""


def require_device_id(payload: bytes | None) -> int:
    """Read the device id from a CMD 213 reply, refusing to guess.

    ``parse_device_id`` returns 0 -- the "uninitialised" sentinel -- for a short
    payload. Fed into a decision, that turns a timeout into "this device is
    unbound", and the config flow answers that by writing CMD 73, which on some
    firmware wipes an existing binding (observed on a W4XUVC: bound before, a
    CMD 213 timeout, CMD 73, unbound after). A missing or short reply raises.
    """
    if payload is None or len(payload) < 8:
        size = 0 if payload is None else len(payload)
        raise DeviceReplyMissing(f"CMD 213 reply missing or too short ({size} bytes)")
    return int.from_bytes(payload[:8], "big")


def auth_accepted(payload: bytes | None) -> bool:
    """Interpret a CMD 86 reply: True accepted, False rejected; raises if absent.

    A timeout is not a rejection. Reporting it as one would tell the user their
    secret is wrong when the radio link simply dropped the reply.
    """
    if not payload:
        raise DeviceReplyMissing("no reply to CMD 86")
    return payload[0] == 1


def normalize_device_secret(value: str) -> bytes:
    """Turn a secret as Petkit reports it into the 8 bytes CMD 86 expects.

    Petkit's servers issue each fountain a 6-byte secret, shown as 12 hex
    characters (the cloud API's ``secret`` field, or ``secret:...`` in the
    Android app's logs). On the wire it is **left**-padded with zero bytes to 8.
    That differs from the secrets this integration generates itself, which are
    a full 8 bytes -- right-padding a 6-byte secret yields a different payload
    that the device rejects.

    Accepts 12 or 16 hex characters, ignoring whitespace, ``:`` and ``-``.
    Raises ``ValueError`` for anything else.
    """
    cleaned = re.sub(r"[\s:\-]", "", value or "")
    if not re.fullmatch(r"[0-9a-fA-F]{12}|[0-9a-fA-F]{16}", cleaned):
        raise ValueError("expected 12 or 16 hexadecimal characters")
    raw = bytes.fromhex(cleaned)
    return bytes(8 - len(raw)) + raw


def build_init_payload(device_id: int, secret: bytes) -> list[int]:
    """Build the 16-byte payload for CMD 73 (device init).

    Layout: 8-byte device_id (big-endian unsigned) + 8-byte secret.
    """
    id_bytes = list(struct.pack(">Q", device_id))
    padded_secret = list(secret[:8].ljust(8, b"\x00"))
    return id_bytes + padded_secret


def build_full_settings_payload(data: PetkitFountainData, **overrides: int) -> list[int] | None:
    """Build a CMD 221 payload from current data with field overrides.

    This is the single shared helper used by switch, number, and time platforms.
    """
    if data.alias in CTW3_ALIASES:
        smart_inductive_switch = overrides.get("smart_inductive_switch", data.smart_inductive_switch)
        battery_inductive_switch = overrides.get("battery_inductive_switch", data.battery_inductive_switch)
        if smart_inductive_switch is None or battery_inductive_switch is None:
            return None
        return build_settings_payload_ctw3(
            smart_work=overrides.get("smart_time_on", data.smart_time_on),
            smart_sleep=overrides.get("smart_time_off", data.smart_time_off),
            battery_work_time=overrides.get("battery_work_time", data.battery_work_time),
            battery_sleep_time=overrides.get("battery_sleep_time", data.battery_sleep_time),
            smart_inductive_switch=smart_inductive_switch,
            battery_inductive_switch=battery_inductive_switch,
            led_switch=overrides.get("led_switch", data.led_switch),
            led_brightness=overrides.get("led_brightness", data.led_brightness),
            dnd_enabled=overrides.get("do_not_disturb_switch", data.do_not_disturb_switch),
            child_lock=overrides.get("is_locked", data.is_locked),
        )
    return build_settings_payload_generic(
        smart_work=overrides.get("smart_time_on", data.smart_time_on),
        smart_sleep=overrides.get("smart_time_off", data.smart_time_off),
        led_switch=overrides.get("led_switch", data.led_switch),
        led_brightness=overrides.get("led_brightness", data.led_brightness),
        led_on_minutes=overrides.get("led_on_minutes", data.led_on_minutes),
        led_off_minutes=overrides.get("led_off_minutes", data.led_off_minutes),
        dnd_enabled=overrides.get("do_not_disturb_switch", data.do_not_disturb_switch),
        dnd_start_minutes=overrides.get("dnd_start_minutes", data.dnd_start_minutes),
        dnd_end_minutes=overrides.get("dnd_end_minutes", data.dnd_end_minutes),
        child_lock=overrides.get("is_locked", data.is_locked),
    )


def build_settings_payload_ctw3(
    smart_work: int,
    smart_sleep: int,
    battery_work_time: int = 0,
    battery_sleep_time: int = 0,
    led_switch: int = 0,
    led_brightness: int = 1,
    dnd_enabled: int = 0,
    child_lock: int = 0,
    smart_inductive_switch: int = 0,
    battery_inductive_switch: int = 0,
) -> list[int]:
    """Build the payload for CMD 221 (write settings) for CTW3 devices.

    Layout (12 bytes):
    [smart_work, smart_sleep,
     batt_work_hi, batt_work_lo, batt_sleep_hi, batt_sleep_lo,
     led_switch, led_brightness, dnd_enabled, child_lock,
     smart_inductive_switch, battery_inductive_switch]
    """
    return [
        smart_work,
        smart_sleep,
        (battery_work_time >> 8) & 0xFF,
        battery_work_time & 0xFF,
        (battery_sleep_time >> 8) & 0xFF,
        battery_sleep_time & 0xFF,
        led_switch,
        led_brightness,
        dnd_enabled,
        child_lock,
        smart_inductive_switch,
        battery_inductive_switch,
    ]


def build_settings_payload_generic(
    smart_work: int,
    smart_sleep: int,
    led_switch: int = 0,
    led_brightness: int = 1,
    led_on_minutes: int = 0,
    led_off_minutes: int = 0,
    dnd_enabled: int = 0,
    dnd_start_minutes: int = 0,
    dnd_end_minutes: int = 0,
    child_lock: int = 0,
) -> list[int]:
    """Build the payload for CMD 221 (write settings) for W5/CTW2 devices.

    Layout: [smart_work, smart_sleep, led_switch, led_brightness,
             led_on_hi, led_on_lo, led_off_hi, led_off_lo,
             dnd_enabled, dnd_start_hi, dnd_start_lo, dnd_end_hi, dnd_end_lo,
             child_lock]
    """
    return [
        smart_work,
        smart_sleep,
        led_switch,
        led_brightness,
        (led_on_minutes >> 8) & 0xFF,
        led_on_minutes & 0xFF,
        (led_off_minutes >> 8) & 0xFF,
        led_off_minutes & 0xFF,
        dnd_enabled,
        (dnd_start_minutes >> 8) & 0xFF,
        dnd_start_minutes & 0xFF,
        (dnd_end_minutes >> 8) & 0xFF,
        dnd_end_minutes & 0xFF,
        child_lock,
    ]


def build_change_mode_payload(power: int, mode: int) -> list[int]:
    """Build the payload for CMD 220 (change mode) for non-CTW3 devices.

    Layout: [power, mode], matching bytes 0-1 of the CMD 210 response.
    """
    return [power, mode]


def build_ctw3_mode_payload(power: int, suspend: int, mode: int) -> list[int]:
    """Build the payload for CMD 220 (change mode) for CTW3 devices.

    Layout: [power, suspend, mode]

    The suspend byte controls pump activation:
      - 1 = running (Normal, or Smart cycling on its own timer)
      - 0 = suspended (pump paused, LED off)
    A CTW3 switched to Smart from its own button reports [1, 1, 2]; sending
    [1, 0, 2] leaves it suspended. When powering off, suspend is forced to 0.
    """
    if power == 0:
        suspend = 0
    return [power, suspend, mode]


def build_ctw3_select_mode_payload(mode: int) -> list[int]:
    """Build a CMD 220 payload for a user mode-select on CTW3.

    Selecting a mode in the HA UI always implies power=1: the user expects
    that mode to *run*. We deliberately ignore the cached ``power_status``
    here because byte[0] of CMD 210 can momentarily be reported as 0 while
    the device is in smart-mode sleep cycle. Coupling the mode select to
    that cached value caused Smart→Normal to silently send [0, 0, 1] and
    leave the pump off.

    Returns:
      - Normal (mode=1): [1, 1, 1]  (power on, running)
      - Smart  (mode=2): [1, 1, 2]  (power on, running on the smart timer)
    """
    return build_ctw3_mode_payload(1, 1, mode)
