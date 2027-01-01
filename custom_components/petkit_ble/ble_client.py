"""Petkit BLE protocol client."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import struct
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import datetime

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakCharacteristicNotFoundError
from bleak_retry_connector import establish_connection

from .const import (
    ALIAS_CTW3,
    ALIAS_W4XUVC,
    AUTH_STEP_DELAY,
    BLE_NOTIFY_UUID,
    BLE_WRITE_UUID,
    CMD_AUTH_VERIFY,
    CMD_DEVICE_INIT,
    CMD_GET_BATTERY,
    CMD_GET_CONFIG,
    CMD_GET_DEVICE_INFO,
    CMD_GET_EXT_DND,
    CMD_GET_EXT_LIGHT,
    CMD_GET_FIRMWARE,
    CMD_GET_STATE,
    CMD_SET_TIME,
    CTW3_ALIASES,
    CTW3_STATE_PAYLOAD_MIN_LEN,
    DEFAULT_FLOW_DIVISOR,
    DEFAULT_FLOW_RATE_LPM,
    DEFAULT_POWER_COEFF_W,
    DEFAULT_TIME_SYNC_OFFSET,
    FILTER_LIFE_NORMAL_DAYS,
    FILTER_LIFE_SMART_DAYS,
    FLOW_DIVISOR,
    FLOW_RATE_LPM,
    FRAME_END,
    FRAME_HEADER,
    FRAME_TYPE_SEND,
    GATT_SERIAL_NUMBER_UUID,
    GENERIC_STATE_PAYLOAD_MIN_LEN,
    KNOWN_ALIASES,
    POWER_COEFF_W,
)
from .protocol import (
    AuthenticationRejected,
    auth_accepted,
    build_init_payload,
    build_time_sync_payload,
    parse_extended_schedule_payload,
    require_device_id,
)

_LOGGER = logging.getLogger(__name__)

# A stalled backend can keep retrying a GATT operation before the response timer starts.
_GATT_TIMEOUT = 10.0


@contextlib.asynccontextmanager
async def _cleanup_step(operation: str) -> AsyncIterator[None]:
    """Bound each cleanup step independently so disconnect still runs after a stalled unsubscribe."""
    try:
        async with asyncio.timeout(_GATT_TIMEOUT):
            yield
    except TimeoutError:
        _LOGGER.warning("Timed out during BLE %s", operation)
    except Exception:
        _LOGGER.debug("BLE %s failed", operation, exc_info=True)


@dataclass
class PetkitFountainData:
    """Parsed state of a Petkit fountain."""

    alias: str = ""
    firmware: str = ""
    hardware_version: str = ""
    rssi: int | None = None

    # Power & mode (CMD 210)
    power_status: int = 0  # 0=off, 1=on
    mode: int = 0  # 0=unknown/off, 1=normal, 2=smart
    running_status: int = 0
    dnd_state: int = 0

    # Warnings
    warning_breakdown: int = 0
    warning_water_missing: int = 0
    warning_filter: int = 0

    # Pump runtime (seconds)
    pump_runtime: int = 0
    pump_runtime_today: int = 0

    # Filter
    filter_percent: int = 0

    # CTW3-specific fields
    suspend_status: int = 0
    electric_status: int = 0
    low_battery: int = 0
    detect_status: int = 0
    supply_voltage_mv: int = 0
    battery_voltage_mv: int = 0
    battery_percent: int = 0
    module_status: int | None = None

    # CMD 211 config fields
    smart_time_on: int = 0  # minutes
    smart_time_off: int = 0  # minutes
    led_switch: int = 0
    led_brightness: int = 1
    do_not_disturb_switch: int = 0
    is_locked: int = 0

    # DND schedule (from CMD 211 or CMD 216)
    dnd_start_minutes: int = 0  # minutes from midnight
    dnd_end_minutes: int = 0
    dnd_schedule: tuple[tuple[int, int], ...] = ()
    dnd_schedule_raw: bytes = b""

    # LED schedule (from CMD 211 or CMD 215)
    led_on_minutes: int = 0  # minutes from midnight
    led_off_minutes: int = 0
    led_schedule: tuple[tuple[int, int], ...] = ()
    led_schedule_raw: bytes = b""

    # Drink statistics
    drink_event_count: int = 0

    # Cleaning guidance
    last_cleaned: datetime | None = None
    days_since_clean: int | None = None

    # CMD 66 battery (raw ADC voltage, little-endian, for non-CTW3)
    battery_voltage_mv_66: int = 0

    # GATT Device Information Service
    serial_number: str = ""

    # CTW3 battery working/sleep times (for settings write-back)
    battery_work_time: int = 0
    battery_sleep_time: int = 0
    smart_inductive_switch: int | None = None
    battery_inductive_switch: int | None = None

    # Raw CMD 210 payload as last received. Kept so the coordinator can log
    # a byte-by-byte diff between consecutive polls — a diagnostic aid for
    # reverse-engineering CTW3 fields whose offsets are not yet known
    # (notably ``detect_status``; see issue #65).
    raw_state: bytes = b""

    # Bytes 26..29 of the CTW3 30-byte CMD 210 payload. Currently unparsed
    # — exposed via a hidden diagnostic sensor so users can graph their
    # behaviour while we narrow down which byte carries the real
    # ``detect_status``. Always empty for non-CTW3 devices and for older
    # CTW3 firmware that returns only 26 bytes.
    state_tail: bytes = b""

    # True once a CMD 211 (read settings) response has been parsed at least
    # once for this entry. Some firmware revisions never reply to CMD 211
    # (observed on CTW3 fw 111). When this flag is False, the cached
    # settings fields are still at dataclass defaults — writing CMD 221
    # would zero out smart-cycle / battery / DND / lock values on the
    # device. protocol.build_full_settings_payload logs a one-shot warning
    # in that case.
    config_loaded: bool = False

    @property
    def is_ctw3(self) -> bool:
        """Return True if device uses the CTW3 extended state format."""
        return self.alias in CTW3_ALIASES

    @property
    def has_battery(self) -> bool:
        """Return True if device supports battery operation."""
        return self.is_ctw3

    @property
    def has_uvc(self) -> bool:
        """Return True if device features UV-C sterilization."""
        return self.is_ctw3 or self.alias == ALIAS_W4XUVC

    @property
    def is_pump_running(self) -> bool:
        """Return True when the pump is actively running."""
        return self.running_status == 1

    @property
    def is_on_ac_power(self) -> bool:
        """Return True when the fountain is powered from AC (mains).

        AC-only models (W4/W5/CTW2) are always mains-powered. Battery-capable
        CTW3 models report 1 while charging on external power and 2 when the
        battery is full; 0 means battery operation.
        """
        if not self.is_ctw3:
            return True
        return self.electric_status != 0

    @property
    def power_w(self) -> float:
        """Instantaneous power draw in watts.

        Only reported while the pump is running and the device is on AC power;
        on battery (CTW3) or when idle the draw from the mains is 0 W.
        """
        if not self.is_pump_running or not self.is_on_ac_power:
            return 0.0
        return POWER_COEFF_W.get(self.alias, DEFAULT_POWER_COEFF_W)

    @property
    def filter_days_remaining(self) -> int:
        """Estimate remaining filter life in days."""
        if self.mode in (0, 1):
            # Normal mode: pump runs continuously, filter lasts 60 days at 100%
            return math.ceil(self.filter_percent / 100 * FILTER_LIFE_NORMAL_DAYS)

        # Smart mode: adjust by duty cycle
        time_on, time_off = self.smart_time_on, self.smart_time_off
        if time_on == 0:
            return math.ceil(self.filter_percent / 100 * FILTER_LIFE_NORMAL_DAYS)
        return math.ceil(((self.filter_percent / 100 * FILTER_LIFE_SMART_DAYS) * (time_on + time_off)) / time_on)

    @property
    def water_purified_today_liters(self) -> float:
        """Estimated water purified today in litres."""
        flow_rate = FLOW_RATE_LPM.get(self.alias, DEFAULT_FLOW_RATE_LPM)
        divisor = FLOW_DIVISOR.get(self.alias, DEFAULT_FLOW_DIVISOR)
        return (flow_rate * self.pump_runtime_today / 60) / divisor

    @property
    def energy_today_kwh(self) -> float:
        """Estimated energy used today in kWh."""
        coeff = POWER_COEFF_W.get(self.alias, DEFAULT_POWER_COEFF_W)
        return coeff * self.pump_runtime_today / 3600 / 1000

    @property
    def energy_today_wh(self) -> float:
        """Estimated energy used today in Wh (readable form of ``energy_today_kwh``)."""
        return self.energy_today_kwh * 1000


class PetkitBleClient:
    """BLE client for Petkit water fountains implementing the Petkit protocol."""

    def __init__(
        self,
        ble_device: BLEDevice,
        time_sync_offset: int = DEFAULT_TIME_SYNC_OFFSET,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialise with a discovered BLE device.

        ``now_fn`` returns the current timezone-aware time used for the CMD 84
        clock sync (pass Home Assistant's ``dt_util.now`` so the device uses
        the configured HA timezone). Defaults to the system local time.
        """
        self._device = ble_device
        self._time_sync_offset = time_sync_offset
        self._now_fn = now_fn
        self._client: BleakClient | None = None
        self._rx_buf: bytearray = bytearray()
        self._rx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._seq: int = 0
        self._serial_from_cmd213: str = ""

    # ------------------------------------------------------------------
    # Frame encode / decode
    # ------------------------------------------------------------------

    def _build_frame(self, cmd: int, type_: int, seq: int, data: list[int]) -> bytes:
        """Build a Petkit protocol frame."""
        payload = bytes(data)
        frame = FRAME_HEADER + bytes([cmd, type_, seq, len(payload), 0x00]) + payload + bytes([FRAME_END])
        return frame

    def _parse_frame(self, raw: bytes) -> tuple[int, int, int, bytes] | None:
        """Parse a complete Petkit frame.

        Returns (cmd, type_, seq, payload) or None if the frame is invalid.
        """
        if len(raw) < 9:
            return None
        if raw[:3] != FRAME_HEADER:
            return None
        if raw[-1] != FRAME_END:
            return None
        cmd = raw[3]
        type_ = raw[4]
        seq = raw[5]
        data_len = raw[6]
        # byte[7] is reserved
        payload = raw[8 : 8 + data_len]
        return cmd, type_, seq, payload

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return seq

    # ------------------------------------------------------------------
    # Notification handler (accumulates multi-packet responses)
    # ------------------------------------------------------------------

    def _on_notify(self, _sender: int, data: bytearray) -> None:
        """Handle incoming BLE notification data."""
        self._rx_buf.extend(data)
        # Need at least header(3) + cmd/type/seq/len/reserved(5) = 8 bytes to read length
        if len(self._rx_buf) < 8:
            return
        data_len = self._rx_buf[6]
        # Total frame = header(3) + meta(5) + payload(data_len) + end(1)
        expected_len = 8 + data_len + 1
        if len(self._rx_buf) >= expected_len and self._rx_buf[expected_len - 1] == FRAME_END:
            self._rx_queue.put_nowait(bytes(self._rx_buf[:expected_len]))
            del self._rx_buf[:expected_len]

    # ------------------------------------------------------------------
    # Low-level send/receive
    # ------------------------------------------------------------------

    async def _send_and_wait(
        self,
        cmd: int,
        type_: int,
        data: list[int],
        timeout: float = 5.0,
        *,
        quiet: bool = False,
    ) -> bytes | None:
        """Send a command frame and wait for the matching response.

        Unsolicited notifications with a different cmd byte (e.g. CTW3 CMD 230
        extended state pushes) are discarded while waiting for the expected reply.

        ``quiet=True`` demotes the per-poll timeout warning to DEBUG. Use it for
        commands that are known to never reply on certain firmware revisions
        (e.g. CMD 211 on CTW3 fw 111) so the log is not flooded; the higher
        coordinator layer is responsible for surfacing the user-visible warning.
        """
        assert self._client is not None
        seq = self._next_seq()
        frame = self._build_frame(cmd, type_, seq, data)
        try:
            async with asyncio.timeout(_GATT_TIMEOUT):
                await self._client.write_gatt_char(BLE_WRITE_UUID, frame, response=False)
        except TimeoutError as exc:
            raise TimeoutError(f"Timed out writing CMD {cmd}") from exc
        sensitive = cmd in (CMD_AUTH_VERIFY, CMD_DEVICE_INIT)
        _LOGGER.debug("TX CMD %d: %s", cmd, "[redacted]" if sensitive else frame.hex())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        log_timeout = _LOGGER.debug if quiet else _LOGGER.warning
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                log_timeout("Timeout waiting for response to CMD %d", cmd)
                return None
            try:
                raw = await asyncio.wait_for(self._rx_queue.get(), remaining)
            except TimeoutError:
                log_timeout("Timeout waiting for response to CMD %d", cmd)
                return None
            parsed = self._parse_frame(raw)
            if parsed is None:
                _LOGGER.debug("Could not parse frame while waiting for CMD %d (%d bytes)", cmd, len(raw))
                continue
            resp_cmd, _resp_type, _resp_seq, payload = parsed
            if resp_cmd != cmd:
                _LOGGER.debug(
                    "Discarding unsolicited CMD %d notification while waiting for CMD %d",
                    resp_cmd,
                    cmd,
                )
                continue
            _LOGGER.debug("RX CMD %d: %s", cmd, "[redacted]" if sensitive else raw.hex())
            return payload

    # ------------------------------------------------------------------
    # Connection helpers
    # ------------------------------------------------------------------

    async def _connect(self) -> None:
        """Establish BLE connection using bleak-retry-connector for reliability."""
        self._client = await establish_connection(
            BleakClient,
            self._device,
            self._device.address,
        )
        await self._start_notify_with_cache_retry()

        self._rx_buf.clear()
        # Discard any stale notifications from a previous connection
        while not self._rx_queue.empty():
            self._rx_queue.get_nowait()
        self._seq = 0
        # Allow device time to settle before sending first command
        await asyncio.sleep(0.5)

    async def _start_notify_with_cache_retry(self) -> None:
        """Subscribe to notifications, refreshing a stale GATT cache on failure.

        The notify characteristic can be missing from the cached GATT database
        even when the device does expose it — for example when the device is
        still bonded to another client (the Petkit app) or when the OS / ESPHome
        proxy holds a stale cached service table. Research confirms the W4X is
        part of the W5 family and does expose notify UUID ``0000aaa1``, so a
        missing characteristic is treated as a possibly-stale cache first: clear
        the cache, reconnect to force a fresh service discovery, and retry once
        before reporting the model as unsupported.
        """
        try:
            async with asyncio.timeout(_GATT_TIMEOUT):
                await self._client.start_notify(BLE_NOTIFY_UUID, self._on_notify)
            return
        except BleakCharacteristicNotFoundError:
            _LOGGER.warning(
                "Notify UUID %s not found for %s; clearing GATT cache and retrying service discovery",
                BLE_NOTIFY_UUID,
                self._device.address,
            )

        await self._clear_cache_and_reconnect()

        try:
            async with asyncio.timeout(_GATT_TIMEOUT):
                await self._client.start_notify(BLE_NOTIFY_UUID, self._on_notify)
        except BleakCharacteristicNotFoundError:
            # Responses are only delivered via notifications, so without this
            # characteristic we cannot communicate at all — re-raise so callers
            # can abort/handle explicitly (config_flow aborts with
            # "unsupported_device").
            _LOGGER.warning(
                "Device %s still does not expose notify UUID %s after a GATT cache refresh; the model is not supported",
                self._device.address,
                BLE_NOTIFY_UUID,
            )
            raise

    async def _clear_cache_and_reconnect(self) -> None:
        """Clear the GATT cache and re-establish the connection to rediscover.

        ``clear_cache`` is not available on every bleak backend / ESPHome-proxy
        client, so it is guarded; when absent, the disconnect + reconnect alone
        often refreshes the cached service table.
        """
        if self._client is not None:
            if hasattr(self._client, "clear_cache"):
                async with _cleanup_step("clear_cache"):
                    await self._client.clear_cache()
            async with _cleanup_step("disconnect"):
                await self._client.disconnect()
        self._client = await establish_connection(
            BleakClient,
            self._device,
            self._device.address,
        )

    async def disconnect(self) -> None:
        """Disconnect from the device, suppressing cleanup errors."""
        if self._client is None:
            return
        client = self._client
        self._client = None
        try:
            async with _cleanup_step("stop_notify"):
                await client.stop_notify(BLE_NOTIFY_UUID)
        finally:
            async with _cleanup_step("disconnect"):
                await client.disconnect()

    # ------------------------------------------------------------------
    # Authentication sequence
    # ------------------------------------------------------------------

    async def _authenticate(
        self,
        alias: str,
        secret: bytes | None = None,
        *,
        sync_time: bool = True,
    ) -> None:
        """Run Petkit auth: CMD 213 → CMD 86 with stored secret → CMD 84.

        Uses the stored secret from config_entry.data (set during device init).
        CMD 73 is NOT sent here — it is only used during initial device setup.
        Read-only diagnostics may skip CMD 84 by setting ``sync_time=False``.
        """
        # CMD 213 — get device info (contains serial number at bytes 8+)
        payload_213 = await self._send_and_wait(CMD_GET_DEVICE_INFO, FRAME_TYPE_SEND, [])
        if payload_213 is None or len(payload_213) < 8:
            byte_count = len(payload_213) if payload_213 is not None else 0
            raise RuntimeError(f"CMD 213 failed or response too short (got {byte_count} bytes)")

        # Extract serial number from CMD 213 if available (bytes 8+)
        if len(payload_213) > 8:
            self._serial_from_cmd213 = payload_213[8:].decode("utf-8", errors="ignore").strip()
        else:
            self._serial_from_cmd213 = ""

        await asyncio.sleep(AUTH_STEP_DELAY)

        # CMD 86 — verify with stored secret
        if secret is None:
            secret = bytes(8)  # zero secret for uninitialized devices
        payload_86 = await self._send_and_wait(CMD_AUTH_VERIFY, FRAME_TYPE_SEND, list(secret[:8]))
        await asyncio.sleep(AUTH_STEP_DELAY)
        if not auth_accepted(payload_86):
            raise AuthenticationRejected("Authentication failed (CMD 86 rejected)")

        _LOGGER.debug("Authentication complete for %s", alias)

        if not sync_time:
            return

        # CMD 84 — set device time
        now = self._now_fn() if self._now_fn else None
        time_bytes = build_time_sync_payload(now, self._time_sync_offset)
        await self._send_and_wait(CMD_SET_TIME, FRAME_TYPE_SEND, time_bytes)
        await asyncio.sleep(AUTH_STEP_DELAY)

    # ------------------------------------------------------------------
    # Response parsers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_state_ctw3(data: PetkitFountainData, payload: bytes) -> None:
        """Parse CMD 210 response for CTW3 (26+ bytes)."""
        if len(payload) < 26:
            _LOGGER.warning("CTW3 state payload too short: %d bytes", len(payload))
            return
        data.raw_state = bytes(payload)
        # Bytes 26..29 are not yet decoded by this parser — see issue #65.
        # Captured raw so the user (and future maintainers) can correlate
        # them with observed pet-detection events via the diagnostic sensor.
        data.state_tail = bytes(payload[26:30]) if len(payload) >= 30 else b""
        data.power_status = payload[0]
        data.suspend_status = payload[1]
        # The CTW3 firmware has been observed to transiently report mode=0 during
        # the smart-mode sleep phase. Treating that as ground truth would make
        # the mode select show "Unknown" (it returns None for unknown values)
        # and any subsequent power-switch toggle would read data.mode == 0/1,
        # sending the wrong CMD 220 payload and kicking the device out of smart
        # mode. We therefore only update ``mode`` when the new value is a known
        # mode (1=normal, 2=smart). See issue #57.
        new_mode = payload[2]
        if new_mode in (1, 2):
            data.mode = new_mode
        else:
            _LOGGER.debug(
                "CTW3 reported mode=%d; keeping latched mode=%d",
                new_mode,
                data.mode,
            )
        data.electric_status = payload[3]
        data.dnd_state = payload[4]
        data.warning_breakdown = payload[5]
        data.warning_water_missing = payload[6]
        data.low_battery = payload[7]
        data.warning_filter = payload[8]
        data.pump_runtime = struct.unpack_from(">I", payload, 9)[0]
        data.filter_percent = payload[13]
        data.running_status = payload[14]
        data.pump_runtime_today = struct.unpack_from(">I", payload, 15)[0]
        # Normalize to 0/1: CTW3 firmware 111 has been observed to use
        # value 2 (not 1) when the proximity sensor sees a pet. Treating any
        # non-zero value as "detected" makes the field future-proof against
        # other bit patterns (issue #65).
        data.detect_status = 1 if payload[19] else 0
        data.supply_voltage_mv = struct.unpack_from(">h", payload, 20)[0]
        data.battery_voltage_mv = struct.unpack_from(">h", payload, 22)[0]
        data.battery_percent = payload[24]
        data.module_status = payload[25]
        _LOGGER.debug(
            "CTW3 state: power=%d suspend=%d mode_raw=%d mode_latched=%d running=%d "
            "detect=%d electric=%d battery=%d%% filter=%d%% (raw=%s)",
            data.power_status,
            data.suspend_status,
            new_mode,
            data.mode,
            data.running_status,
            data.detect_status,
            data.electric_status,
            data.battery_percent,
            data.filter_percent,
            payload.hex(),
        )

    @staticmethod
    def _parse_state_generic(data: PetkitFountainData, payload: bytes) -> None:
        """Parse CMD 210 response for W4/W5/CTW2 (12+ bytes)."""
        if len(payload) < 12:
            _LOGGER.warning("State payload too short: %d bytes", len(payload))
            return
        data.raw_state = bytes(payload)
        data.power_status = payload[0]
        # When the device is powered off it reports mode=0, which has no entry
        # in the mode map and would cause the select entity to show "Unknown".
        # Only update mode when the raw value is a known mode (1=normal, 2=smart).
        # This mirrors the latch behaviour in _parse_state_ctw3 (issue #57 / #106).
        mode_raw = payload[1]
        if mode_raw in (1, 2):
            data.mode = mode_raw
        else:
            _LOGGER.debug(
                "Generic device reported mode=%d; keeping latched mode=%d",
                mode_raw,
                data.mode,
            )
        data.dnd_state = payload[2]
        data.warning_breakdown = payload[3]
        data.warning_water_missing = payload[4]
        data.warning_filter = payload[5]
        data.pump_runtime = struct.unpack_from(">I", payload, 6)[0]
        data.filter_percent = payload[10]
        data.running_status = payload[11]
        if len(payload) >= 16:
            data.pump_runtime_today = struct.unpack_from(">I", payload, 12)[0]
        if len(payload) >= 17:
            data.smart_time_on = payload[16]
        if len(payload) >= 18:
            data.smart_time_off = payload[17]

    @staticmethod
    def _parse_config_ctw3(data: PetkitFountainData, payload: bytes) -> None:
        """Parse CMD 211 response for CTW3.

        Layout matches build_settings_payload_ctw3 (idx 6=led_switch,
        7=led_brightness, 8=dnd, 9=child_lock).
        """
        if len(payload) < 8:
            return
        data.smart_time_on = payload[0]
        data.smart_time_off = payload[1]
        data.battery_work_time = struct.unpack_from(">H", payload, 2)[0]
        data.battery_sleep_time = struct.unpack_from(">H", payload, 4)[0]
        data.led_switch = payload[6]
        data.led_brightness = payload[7]
        if len(payload) >= 9:
            data.do_not_disturb_switch = payload[8]
        if len(payload) >= 10:
            data.is_locked = payload[9]
        if len(payload) >= 11:
            data.smart_inductive_switch = payload[10]
        if len(payload) >= 12:
            data.battery_inductive_switch = payload[11]
        data.config_loaded = True

    @staticmethod
    def _parse_config_generic(data: PetkitFountainData, payload: bytes) -> None:
        """Parse CMD 211 response for W5/CTW2."""
        if len(payload) < 9:
            return
        data.smart_time_on = payload[0]
        data.smart_time_off = payload[1]
        data.led_switch = payload[2]
        data.led_brightness = payload[3]
        if len(payload) >= 8:
            data.led_on_minutes = struct.unpack_from(">H", payload, 4)[0]
            data.led_off_minutes = struct.unpack_from(">H", payload, 6)[0]
        data.do_not_disturb_switch = payload[8]
        if len(payload) >= 13:
            data.dnd_start_minutes = struct.unpack_from(">H", payload, 9)[0]
            data.dnd_end_minutes = struct.unpack_from(">H", payload, 11)[0]
        if len(payload) >= 14:
            data.is_locked = payload[13]
        data.config_loaded = True

    # ------------------------------------------------------------------
    # Device initialization (first-time setup only)
    # ------------------------------------------------------------------

    async def async_check_initialized(self) -> tuple[bool, int]:
        """Connect, read device ID, return (initialized, device_id).

        A device_id of 0 means uninitialized.
        """
        try:
            await self._connect()
            payload = await self._send_and_wait(CMD_GET_DEVICE_INFO, FRAME_TYPE_SEND, [])
            # Raises DeviceReplyMissing on a timeout: an unread device is NOT an
            # uninitialised one, and the caller writes CMD 73 to the latter.
            device_id = require_device_id(payload)
            return device_id != 0, device_id
        finally:
            await self.disconnect()

    async def async_verify_secret(self, secret: bytes, alias: str = "") -> bool:
        """Connect and verify an existing secret without changing the pairing.

        Adopts a fountain that is already bound (typically by the PetKit app) by
        reusing its secret instead of re-pairing with CMD 73 -- which some firmware
        ACKs with 0x01 and then silently discards. Returns True only when CMD 86
        accepts the secret and a complete CMD 210 state read succeeds;
        connection errors propagate to the caller.
        """
        try:
            await self._connect()
            await self._authenticate(alias or "verify", secret)
            data = PetkitFountainData(alias=alias)
            await self._async_read_state(data)
            return True
        finally:
            await self.disconnect()

    async def async_init_device(self, device_id: int, secret: bytes) -> bool:
        """Connect, initialize device with CMD 73, verify with CMD 86, disconnect.

        Returns True on success.
        """
        try:
            await self._connect()
            payload = build_init_payload(device_id, secret)
            resp = await self._send_and_wait(CMD_DEVICE_INIT, FRAME_TYPE_SEND, payload)
            if resp is None or len(resp) == 0 or resp[0] != 1:
                return False
            # Verify with CMD 86
            await asyncio.sleep(AUTH_STEP_DELAY)
            payload_86 = await self._send_and_wait(CMD_AUTH_VERIFY, FRAME_TYPE_SEND, list(secret[:8]))
            return payload_86 is not None and len(payload_86) > 0 and payload_86[0] == 1
        finally:
            await self.disconnect()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def _async_read_state(self, data: PetkitFountainData) -> None:
        """Read mandatory state and retain model inference for subsequent reads."""
        # CMD 210 — device state
        payload_210 = await self._send_and_wait(CMD_GET_STATE, FRAME_TYPE_SEND, [])
        if payload_210 is None:
            byte_count = len(payload_210) if payload_210 is not None else 0
            raise RuntimeError(f"CMD 210 failed or response too short (got {byte_count} bytes)")

        # Self-heal: when the stored alias is unknown (e.g. a MAC was
        # baked into CONF_MODEL because the BLE local name was not
        # available at config-flow time), infer the real model from
        # the CMD 210 payload length. Generic devices return ≤18 bytes;
        # CTW3 devices return ≥26 bytes (typically 30).
        if data.alias not in KNOWN_ALIASES and len(payload_210) >= CTW3_STATE_PAYLOAD_MIN_LEN:
            _LOGGER.warning(
                "Inferring CTW3 alias from CMD 210 payload length %d "
                "(stored alias %r is not a known model). The coordinator "
                "will persist this correction to the config entry.",
                len(payload_210),
                data.alias,
            )
            data.alias = ALIAS_CTW3

        min_payload_length = CTW3_STATE_PAYLOAD_MIN_LEN if data.alias in CTW3_ALIASES else GENERIC_STATE_PAYLOAD_MIN_LEN
        if len(payload_210) < min_payload_length:
            raise RuntimeError(
                f"CMD 210 failed or response too short (got {len(payload_210)} bytes, "
                f"expected at least {min_payload_length})"
            )

        if data.alias in CTW3_ALIASES:
            self._parse_state_ctw3(data, payload_210)
        else:
            self._parse_state_generic(data, payload_210)

    async def _async_probe_extended_schedules(self, data: PetkitFountainData) -> None:
        """Read extended schedule data without changing CTW3 configuration."""
        if not data.is_ctw3:
            return

        probes = (
            (CMD_GET_EXT_LIGHT, "light", "led_schedule_raw", "led_schedule"),
            (CMD_GET_EXT_DND, "DND", "dnd_schedule_raw", "dnd_schedule"),
        )
        for command, label, raw_field, schedule_field in probes:
            payload = await self._send_and_wait(
                command,
                FRAME_TYPE_SEND,
                [],
                timeout=2.0,
                quiet=True,
            )
            if payload is None:
                _LOGGER.debug("CTW3 CMD %d %s schedule probe returned no reply", command, label)
                continue

            try:
                _config, slots = parse_extended_schedule_payload(payload)
            except ValueError as err:
                _LOGGER.debug(
                    "CTW3 CMD %d %s schedule probe returned an unsupported payload (%d bytes, raw=%s): %s",
                    command,
                    label,
                    len(payload),
                    payload.hex(),
                    err,
                )
                continue

            setattr(data, raw_field, bytes(payload))
            setattr(data, schedule_field, slots)
            first_slot = slots[0] if slots else (0, 0)
            if command == CMD_GET_EXT_LIGHT:
                data.led_on_minutes, data.led_off_minutes = first_slot
            else:
                data.dnd_start_minutes, data.dnd_end_minutes = first_slot
            _LOGGER.debug(
                "CTW3 CMD %d %s schedule probe succeeded: slots=%s raw=%s",
                command,
                label,
                slots,
                payload.hex(),
            )

    async def async_poll_state(
        self,
        alias: str,
        secret: bytes | None,
        previous_data: PetkitFountainData,
    ) -> PetkitFountainData:
        """Refresh only CMD 210 state while retaining full-poll metadata."""
        data = replace(previous_data)
        data.alias = alias
        try:
            await self._connect()
            await self._authenticate(alias, secret)
            await self._async_read_state(data)
        finally:
            await self.disconnect()
        return data

    async def async_probe_extended_dnd(
        self,
        alias: str,
        secret: bytes | None = None,
    ) -> bytes | None:
        """Read CMD 216 once without changing device configuration."""
        try:
            await self._connect()
            await self._authenticate(alias, secret, sync_time=False)
            return await self._send_and_wait(
                CMD_GET_EXT_DND,
                FRAME_TYPE_SEND,
                [],
                timeout=2.0,
                quiet=True,
            )
        finally:
            await self.disconnect()

    async def async_poll(
        self,
        alias: str,
        secret: bytes | None = None,
        *,
        initial_mode: int | None = None,
    ) -> PetkitFountainData:
        """Connect, authenticate, poll all state commands, disconnect.

        Returns a fully-populated PetkitFountainData instance.
        """
        data = PetkitFountainData(alias=alias)
        if initial_mode in (1, 2):
            data.mode = initial_mode
        try:
            await self._connect()
            await self._authenticate(alias, secret)

            # CMD 200 — firmware version: byte[0]=hardware revision, byte[1]=firmware version
            payload_200 = await self._send_and_wait(CMD_GET_FIRMWARE, FRAME_TYPE_SEND, [])
            if payload_200 is not None and len(payload_200) >= 2:
                data.hardware_version = str(payload_200[0])
                data.firmware = str(payload_200[1])
                _LOGGER.debug(
                    "CMD 200 firmware payload: %s → hw=%s fw=%s",
                    payload_200.hex(),
                    data.hardware_version,
                    data.firmware,
                )

            await self._async_read_state(data)

            # CMD 211 — device config (settings)
            # CTW3 firmware 111 is known to never reply to CMD 211, so we
            # demote the timeout to DEBUG for that alias to avoid flooding
            # the log every minute. The coordinator still emits a single
            # WARNING via _reconcile_settings_into() the first time, and
            # the settings cache keeps user-set values intact across polls.
            quiet_211 = data.alias in CTW3_ALIASES
            payload_211 = await self._send_and_wait(CMD_GET_CONFIG, FRAME_TYPE_SEND, [], quiet=quiet_211)
            if payload_211 is not None:
                if data.alias in CTW3_ALIASES:
                    self._parse_config_ctw3(data, payload_211)
                else:
                    self._parse_config_generic(data, payload_211)

            await self._async_probe_extended_schedules(data)

            # CMD 66 — raw ADC voltage (2 bytes little-endian per protocol spec)
            payload_66 = await self._send_and_wait(CMD_GET_BATTERY, FRAME_TYPE_SEND, [0, 0])
            if payload_66 is not None and len(payload_66) >= 2:
                data.battery_voltage_mv_66 = payload_66[0] + payload_66[1] * 256

            # Serial number: prefer GATT DIS, fall back to CMD 213.
            assert self._client is not None
            try:
                async with asyncio.timeout(_GATT_TIMEOUT):
                    sn_bytes = await self._client.read_gatt_char(GATT_SERIAL_NUMBER_UUID)
                data.serial_number = sn_bytes.decode("utf-8", errors="ignore").strip()
                _LOGGER.debug("Serial number (GATT): %s", data.serial_number)
            except Exception:
                _LOGGER.debug("Could not read GATT serial number characteristic")
            if not data.serial_number and getattr(self, "_serial_from_cmd213", ""):
                data.serial_number = self._serial_from_cmd213
                _LOGGER.debug("Serial number (CMD 213): %s", data.serial_number)

        finally:
            await self.disconnect()

        return data

    async def async_send_command(
        self,
        cmd: int,
        data: list[int],
        alias: str,
        secret: bytes | None = None,
    ) -> bool:
        """Connect, authenticate, send a single command, disconnect.

        Returns True only when a matching response is received.
        """
        try:
            await self._connect()
            await self._authenticate(alias, secret)
            response = await self._send_and_wait(cmd, FRAME_TYPE_SEND, data)
            if response is None:
                return False
        except Exception:
            _LOGGER.exception("Error sending CMD %d", cmd)
            return False
        finally:
            await self.disconnect()
        return True
