"""DataUpdateCoordinator for Petkit BLE."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    async_ble_device_from_address,
    async_last_service_info,
    async_register_callback,
    async_scanner_count,
)
from homeassistant.core import callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

from .ble_client import PetkitBleClient, PetkitFountainData
from .const import (
    AC_POLL_INTERVAL,
    CMD_WRITE_DND_SCHEDULE,
    CMD_WRITE_LIGHT_SCHEDULE,
    CMD_WRITE_SETTINGS,
    CONF_ADDRESS,
    CONF_DEVICE_SECRET,
    CONF_MODEL,
    CONF_NAME,
    CONF_TIME_SYNC_OFFSET,
    DEFAULT_TIME_SYNC_OFFSET,
    DOMAIN,
    FULL_POLL_INTERVAL,
    KNOWN_ALIASES,
    MODE_NORMAL,
    MODE_SMART,
    POLL_INTERVAL,
)
from .protocol import (
    build_full_settings_payload,
    parse_extended_schedule_payload,
    update_extended_schedule_payload,
)

_LOGGER = logging.getLogger(__name__)

# Settings fields populated by CMD 211 and writable via CMD 221. When CMD 211
# fails (e.g. CTW3 firmware 111 never responds to it), these would otherwise
# stay at dataclass defaults and silently flip back after every poll, and any
# CMD 221 write would zero out unrelated fields. We cache the last known value
# of each on the coordinator and re-apply it onto fresh poll results so that
# user writes persist across polls even when the device never replies to 211.
_SETTINGS_FIELDS: tuple[str, ...] = (
    "smart_time_on",
    "smart_time_off",
    "led_switch",
    "led_brightness",
    "do_not_disturb_switch",
    "is_locked",
    "battery_work_time",
    "battery_sleep_time",
    "smart_inductive_switch",
    "battery_inductive_switch",
    "led_on_minutes",
    "led_off_minutes",
    "dnd_start_minutes",
    "dnd_end_minutes",
)
_SETTINGS_BYTE_FIELDS = frozenset(
    {
        "smart_time_on",
        "smart_time_off",
        "led_switch",
        "led_brightness",
        "do_not_disturb_switch",
        "is_locked",
        "smart_inductive_switch",
        "battery_inductive_switch",
    }
)
_EXTENDED_SCHEDULE_FIELDS = {
    "led_on_minutes": "led_schedule_raw",
    "led_off_minutes": "led_schedule_raw",
    "dnd_start_minutes": "dnd_schedule_raw",
    "dnd_end_minutes": "dnd_schedule_raw",
}

# How long to wait for a connectable advertisement before giving up. The proxy
# emits adverts every ~500ms, but it can be unavailable for a few seconds while
# it is mid-connect to another device. A 15s grace window covers that case
# without significantly delaying genuine "device powered off" failures.
CONNECTABLE_WAIT_TIMEOUT = 15.0


def _reconcile_settings_into(
    data: PetkitFountainData,
    cache: dict[str, int],
    *,
    warned: bool,
    name: str,
    address: str,
) -> bool:
    """Pure helper for ``PetkitBleCoordinator._reconcile_settings``.

    Mutates ``data`` and ``cache`` in place. Returns the new value of the
    ``warned_no_config`` flag (True once we've emitted the warning).

    Extracted as a free function so it can be unit-tested without
    constructing a full coordinator (which inherits from
    ``DataUpdateCoordinator`` and is awkward to instantiate).
    """
    if data.is_ctw3:
        for field, raw_field in _EXTENDED_SCHEDULE_FIELDS.items():
            if getattr(data, raw_field):
                cache[field] = getattr(data, field)

    if data.config_loaded:
        for field in _SETTINGS_FIELDS:
            raw_field = _EXTENDED_SCHEDULE_FIELDS.get(field)
            if data.is_ctw3 and raw_field is not None and not getattr(data, raw_field):
                continue
            value = getattr(data, field)
            if value is not None:
                cache[field] = value
            elif field in cache:
                setattr(data, field, cache[field])
        return warned
    if cache:
        for field, value in cache.items():
            raw_field = _EXTENDED_SCHEDULE_FIELDS.get(field)
            if data.is_ctw3 and raw_field is not None and getattr(data, raw_field):
                continue
            setattr(data, field, value)
        data.config_loaded = True
        return warned
    if not warned:
        _LOGGER.warning(
            "CMD 211 (read settings) has not yet succeeded for %s (%s, alias=%s); "
            "writing CMD 221 will use defaults for unread fields. The first "
            "successful poll or user-driven write will populate the cache.",
            name,
            address,
            data.alias,
        )
        return True
    return warned


async def _load_settings_cache_into(cache: dict[str, int], store: Any) -> None:
    """Restore persisted settings into the coordinator cache."""
    try:
        stored = await store.async_load()
    except Exception as exc:
        _LOGGER.debug("Failed to load settings store: %s", exc)
        return
    if not isinstance(stored, dict):
        return
    for field in _SETTINGS_FIELDS:
        value = stored.get(field)
        maximum = 0xFF if field in _SETTINGS_BYTE_FIELDS else 0xFFFF
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= maximum:
            cache[field] = value
        elif value is not None:
            _LOGGER.debug("Discarding invalid stored setting %s=%r", field, value)


def _reconcile_mode_into(
    data: PetkitFountainData,
    cached_mode: int | None,
    store: Any | None = None,
) -> int | None:
    """Keep the last known mode when the device reports an unknown value.

    Generic W4/W5/CTW2 devices and CTW3 can both report ``0`` while the pump
    is off or sleeping. Because the mode select only knows about Normal/Smart,
    we preserve the last known valid mode across polls instead of letting the
    UI fall back to ``unknown`` or the dataclass default.
    """
    new_mode = cached_mode
    if data.mode in (MODE_NORMAL, MODE_SMART):
        new_mode = data.mode
    elif cached_mode in (MODE_NORMAL, MODE_SMART):
        data.mode = cached_mode

    if new_mode in (MODE_NORMAL, MODE_SMART) and new_mode != cached_mode and store is not None:
        _save_mode_state_into(store, new_mode)

    return new_mode


def _full_poll_due(last_full_poll: float | None, now: float) -> bool:
    """Return True when full device metadata should be refreshed."""
    return last_full_poll is None or now - last_full_poll >= FULL_POLL_INTERVAL


def _poll_interval_for(data: PetkitFountainData) -> int:
    """Return the next polling interval based on the active power source."""
    return AC_POLL_INTERVAL if data.is_on_ac_power else POLL_INTERVAL


async def _load_mode_state_into(store: Any) -> int | None:
    """Load the persisted mode from a ``Store`` snapshot if one exists.

    Storage failures are swallowed at debug level — they must never block
    integration setup. Invalid modes are discarded.
    """
    try:
        stored = await store.async_load()
    except Exception as exc:
        _LOGGER.debug("Failed to load mode store: %s", exc)
        return None
    if not stored or not isinstance(stored, dict):
        return None
    try:
        mode = int(stored.get("mode", 0))
    except (TypeError, ValueError) as exc:
        _LOGGER.debug("Discarding corrupt mode store: %s", exc)
        return None
    if mode in (MODE_NORMAL, MODE_SMART):
        return mode
    return None


def _save_mode_state_into(store: Any, mode: int) -> None:
    """Schedule saving the mode state to ``Store``."""
    try:
        store.async_delay_save(lambda: {"mode": mode}, 5.0)
    except Exception as exc:
        _LOGGER.debug("Failed to save mode store: %s", exc)


# Byte indices in the CMD 210 payload that are known to change every poll
# (running-uptime ms tick / sequence counter on CTW3 firmware 111). Excluded
# from the diff log so the diff highlights only semantically-meaningful
# changes — making it easy to spot which byte carries an event signal such
# as pet-detection (see issue #65).
_CTW3_NOISE_BYTES: frozenset[int] = frozenset(range(9, 19))


def _diff_state_bytes(
    prev: bytes,
    curr: bytes,
    *,
    noisy: frozenset[int] = _CTW3_NOISE_BYTES,
) -> list[tuple[int, int, int]]:
    """Return ``(index, old, new)`` triples for bytes that changed.

    Indices listed in ``noisy`` are skipped. When the two payloads have
    different lengths the missing positions are treated as ``0x00`` so
    appended/truncated bytes (e.g. the CTW3 tail at indices 26..29 that
    appears only in 30-byte frames) are still reported.
    """
    if not prev:
        return []
    out: list[tuple[int, int, int]] = []
    for i in range(max(len(prev), len(curr))):
        if i in noisy:
            continue
        old = prev[i] if i < len(prev) else 0
        new = curr[i] if i < len(curr) else 0
        if old != new:
            out.append((i, old, new))
    return out


@dataclass
class _DrinkCountState:
    """Mutable holder for the daily drink-event counter.

    Lives on the coordinator across polls. Extracted into a small
    dataclass so the counting and persistence logic can be unit-tested
    via free functions (``_track_drink_event_into`` /
    ``_load_drink_state_into``) without instantiating the full
    ``DataUpdateCoordinator`` chain (which is awkward to mock).
    """

    prev_detect_status: int | None = None
    count: int = 0
    date_iso: str = ""


async def _load_drink_state_into(state: _DrinkCountState, store: Any) -> None:
    """Populate ``state`` from a ``Store`` snapshot if one exists.

    Storage failures are swallowed at debug level — they must never block
    integration setup. A persisted count from a previous day is dropped so
    today's counter starts from zero.
    """
    try:
        stored = await store.async_load()
    except Exception as exc:
        _LOGGER.debug("Failed to load drink-count store: %s", exc)
        return
    if not stored:
        return
    try:
        count = int(stored.get("count", 0))
        state.date_iso = str(stored.get("date") or state.date_iso)
    except (TypeError, ValueError) as exc:
        _LOGGER.debug("Discarding corrupt drink-count store: %s", exc)
        return
    # Defensive: a corrupt or hand-edited store could persist a negative
    # count, which would surface as a negative sensor value. Discard it.
    if count < 0:
        _LOGGER.debug("Discarding negative drink-count from store: %d", count)
        return
    state.count = count
    today_iso = dt_util.now().date().isoformat()
    if state.date_iso != today_iso:
        state.count = 0
        state.date_iso = today_iso


async def _track_drink_event_into(
    state: _DrinkCountState,
    store: Any,
    data: PetkitFountainData,
) -> None:
    """Update ``state`` from a freshly polled ``data``; persist on change.

    Increments on a ``detect_status`` 0 → 1 transition. Resets the counter
    when the local date rolls over so the sensor is genuinely a per-day
    counter. Always writes the current count back onto ``data`` so the
    sensor reflects the latest value even when nothing changed.
    """
    today_iso = dt_util.now().date().isoformat()
    if today_iso != state.date_iso:
        _LOGGER.debug(
            "Daily drink-count rollover %s → %s (was %d)",
            state.date_iso,
            today_iso,
            state.count,
        )
        state.date_iso = today_iso
        state.count = 0

    cur_detect = data.detect_status
    count_changed = False
    if state.prev_detect_status is not None and state.prev_detect_status == 0 and cur_detect == 1:
        state.count += 1
        count_changed = True
        _LOGGER.debug("Drink event detected (count=%d)", state.count)
    state.prev_detect_status = cur_detect
    data.drink_event_count = state.count

    if count_changed:
        try:
            await store.async_save({"count": state.count, "date": state.date_iso})
        except Exception as exc:
            _LOGGER.debug("Failed to persist drink-count store: %s", exc)


@dataclass
class _LastCleanedState:
    """Mutable holder for the last cleaned timestamp state.

    Lives on the coordinator across polls. Extracted into a dataclass so the
    persistence and calculation logic can be unit-tested via free functions
    (``_load_clean_state_into`` / ``_apply_clean_state_into``) without
    instantiating the full ``DataUpdateCoordinator``.
    """

    last_cleaned_iso: str = ""


def _parse_iso_timestamp(raw_iso: str) -> datetime | None:
    """Parse ISO timestamp string cleanly."""
    if not raw_iso or not isinstance(raw_iso, str):
        return None
    try:
        dt = datetime.fromisoformat(raw_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (TypeError, ValueError):
        return None


async def _load_clean_state_into(state: _LastCleanedState, store: Any) -> None:
    """Populate ``state`` from a ``Store`` snapshot if one exists.

    Storage failures are swallowed at debug level — they must never block
    integration setup. Initializes to current time if store is missing or corrupt.
    """
    try:
        stored = await store.async_load()
    except Exception as exc:
        _LOGGER.debug("Failed to load last-cleaned store: %s", exc)
        stored = None

    if stored and isinstance(stored, dict) and stored.get("last_cleaned"):
        raw_iso = str(stored["last_cleaned"])
        if _parse_iso_timestamp(raw_iso) is not None:
            state.last_cleaned_iso = raw_iso
            return

    now_iso = dt_util.now().isoformat()
    state.last_cleaned_iso = now_iso
    try:
        await store.async_save({"last_cleaned": now_iso})
    except Exception as exc:
        _LOGGER.debug("Failed to save initial last-cleaned store: %s", exc)


def _apply_clean_state_into(
    state: _LastCleanedState,
    data: PetkitFountainData,
) -> None:
    """Calculate and set ``last_cleaned`` and ``days_since_clean`` on ``data``."""
    if not state.last_cleaned_iso:
        state.last_cleaned_iso = dt_util.now().isoformat()

    cleaned_dt = _parse_iso_timestamp(state.last_cleaned_iso)
    if cleaned_dt is None:
        cleaned_dt = dt_util.now()
        if isinstance(cleaned_dt, datetime) and cleaned_dt.tzinfo is None:
            cleaned_dt = cleaned_dt.replace(tzinfo=UTC)
        state.last_cleaned_iso = cleaned_dt.isoformat()

    data.last_cleaned = cleaned_dt
    now = dt_util.now()
    if isinstance(now, datetime) and now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    delta_seconds = max(0.0, (now - cleaned_dt).total_seconds())
    data.days_since_clean = int(delta_seconds // 86400)


class PetkitBleCoordinator(DataUpdateCoordinator[PetkitFountainData]):
    """Coordinator that polls a Petkit fountain over BLE."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialise the coordinator from a config entry."""
        self._address: str = config_entry.data[CONF_ADDRESS]
        self._alias: str = config_entry.data[CONF_MODEL]
        self._name: str = config_entry.data[CONF_NAME]
        self._config_entry = config_entry
        self._ble_lock = asyncio.Lock()

        # Stored secret from device initialization (may be None for legacy entries)
        secret_hex = config_entry.data.get(CONF_DEVICE_SECRET)
        try:
            self._secret: bytes | None = bytes.fromhex(secret_hex) if secret_hex else None
        except ValueError:
            _LOGGER.warning("Corrupted device secret for %s, treating as None", self._address)
            self._secret = None

        # Track drink events across polls. The state is held in a small
        # dataclass so the counting + persistence logic can live in free
        # functions (testable without the full coordinator chain). The
        # storage key uses ``config_entry.entry_id`` rather than the raw
        # MAC because storage keys map to filenames under ``.storage/``
        # and colons are invalid on some filesystems (notably Windows).
        self._drink_state = _DrinkCountState(date_iso=dt_util.now().date().isoformat())
        self._drink_store: Store = Store(hass, version=1, key=f"{DOMAIN}_drink_count_{config_entry.entry_id}")
        self._mode_store: Store = Store(hass, version=1, key=f"{DOMAIN}_mode_{config_entry.entry_id}")

        # Track cleaning guidance state (last cleaned timestamp)
        self._clean_state = _LastCleanedState()
        self._clean_store: Store = Store(hass, version=1, key=f"{DOMAIN}_last_cleaned_{config_entry.entry_id}")

        # Cache for settings fields (CMD 211 / CMD 221). See _SETTINGS_FIELDS
        # docstring for rationale. Populated either by a successful CMD 211
        # parse or by an entity-driven write. Persisted because some firmware
        # revisions never reply to CMD 211.
        self._settings_cache: dict[str, int] = {}
        self._settings_store: Store = Store(
            hass,
            version=1,
            key=f"{DOMAIN}_settings_{config_entry.entry_id}",
        )
        self._warned_no_config: bool = False

        # Cache the last valid mode so a device reporting mode=0 while off or
        # sleeping does not make the HA select flicker back to unknown/normal.
        self._mode_cache: int | None = None

        # Previous CMD 210 raw payload, kept so we can log a byte-by-byte
        # diff between consecutive polls (see _diff_state_bytes). Used as a
        # diagnostic aid for issue #65 (CTW3 detect_status offset unknown).
        self._prev_raw_state: bytes = b""
        self._last_full_poll: float | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self._address}",
            update_interval=timedelta(seconds=POLL_INTERVAL),
        )

    async def async_load_persistent_state(self) -> None:
        """Load persisted drink, mode, cleaning, and confirmed setting state.

        Called once before the first refresh so a Home Assistant restart or
        integration reload no longer wipes today's count to zero, loses the
        last known operation mode or settings, or resets the last-cleaned timestamp.
        """
        await _load_drink_state_into(self._drink_state, self._drink_store)
        self._mode_cache = await _load_mode_state_into(self._mode_store)
        await _load_clean_state_into(self._clean_state, self._clean_store)
        await _load_settings_cache_into(self._settings_cache, self._settings_store)

    async def async_reset_last_cleaned(self) -> None:
        """Reset the last-cleaned timestamp to current time and persist."""
        now_iso = dt_util.now().isoformat()
        self._clean_state.last_cleaned_iso = now_iso
        try:
            await self._clean_store.async_save({"last_cleaned": now_iso})
        except Exception as exc:
            _LOGGER.debug("Failed to save last-cleaned store on reset: %s", exc)

        if self.data is not None:
            _apply_clean_state_into(self._clean_state, self.data)
            self.async_set_updated_data(self.data)

    async def async_initialize_ctw3_settings(self) -> None:
        """Initialize unread CTW3 settings with detection disabled."""
        async with self._ble_lock:
            data = self.data
            if data is None or not data.is_ctw3:
                return

            settings = replace(data)
            for field, value in self._settings_cache.items():
                setattr(settings, field, value)
            if settings.smart_inductive_switch is not None and settings.battery_inductive_switch is not None:
                return

            detection_settings = {
                "smart_inductive_switch": 0,
                "battery_inductive_switch": 0,
            }
            payload = build_full_settings_payload(settings, **detection_settings)
            if payload is None:
                _LOGGER.error("Cannot initialize CTW3 settings because the settings payload is incomplete")
                return
            if not await self._async_send_command_locked(CMD_WRITE_SETTINGS, payload):
                _LOGGER.error("Failed to initialize CTW3 settings for %s", self._name)
                return

            for field in _SETTINGS_FIELDS:
                value = detection_settings.get(field, getattr(settings, field))
                if value is not None:
                    self._settings_cache[field] = value
                    setattr(data, field, value)
            data.config_loaded = True
            self._schedule_settings_save()
            self.async_set_updated_data(data)
        await self.async_request_refresh()

    async def _track_drink_event(self, data: PetkitFountainData) -> None:
        """Thin wrapper around ``_track_drink_event_into`` for the poll loop."""
        await _track_drink_event_into(self._drink_state, self._drink_store, data)

    def _log_unreachable_diagnostics(self) -> None:
        """Emit a single diagnostic log line explaining why the device is not connectable.

        Distinguishes between "no scanner has ever seen the device" (likely off
        or out of range) and "device is advertising but no connectable path is
        currently available" (proxy slot busy / non-connectable scanner only).
        """
        try:
            scanner_count_total = async_scanner_count(self.hass, connectable=False)
            scanner_count_conn = async_scanner_count(self.hass, connectable=True)
        except Exception:  # diagnostics must never raise
            scanner_count_total = scanner_count_conn = -1

        last_any = async_last_service_info(self.hass, self._address, connectable=False)
        last_conn = async_last_service_info(self.hass, self._address, connectable=True)

        if last_any is None:
            _LOGGER.warning(
                "%s (%s) is not advertising on any of %d scanner(s) "
                "(connectable scanners: %d). Device may be powered off or out of range.",
                self._name,
                self._address,
                scanner_count_total,
                scanner_count_conn,
            )
            return

        now = time.monotonic()
        age_any = now - last_any.time if last_any.time else 0.0

        if last_conn is None:
            _LOGGER.warning(
                "%s (%s) seen via %s (rssi=%s, %.1fs ago) but no connectable scanner "
                "currently has it (%d connectable / %d total scanners). "
                "Proxy slot may be busy or the advert was not connectable.",
                self._name,
                self._address,
                last_any.source,
                last_any.rssi,
                age_any,
                scanner_count_conn,
                scanner_count_total,
            )
        else:
            age_conn = now - last_conn.time if last_conn.time else 0.0
            _LOGGER.warning(
                "%s (%s) connectable advert seen via %s (rssi=%s, %.1fs ago) "
                "but async_ble_device_from_address returned None. "
                "Likely a transient HA bluetooth state.",
                self._name,
                self._address,
                last_conn.source,
                last_conn.rssi,
                age_conn,
            )

    async def _wait_for_connectable_device(self, timeout: float) -> BLEDevice | None:
        """Wait up to ``timeout`` seconds for a connectable advertisement.

        Returns the resolved BLEDevice, or None if no connectable advertisement
        is seen in time. Uses HA's bluetooth callback so we react as soon as a
        new advert arrives instead of polling.

        The callback is registered *before* the initial address lookup so we
        cannot miss an advertisement that arrives between the lookup and the
        registration.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()

        @callback
        def _on_advertisement(
            _service_info: BluetoothServiceInfoBleak,
            _change: BluetoothChange,
        ) -> None:
            if not future.done():
                future.set_result(None)

        cancel = async_register_callback(
            self.hass,
            _on_advertisement,
            {"address": self._address, "connectable": True},
            BluetoothScanningMode.PASSIVE,
        )
        try:
            # Re-check immediately after registration to close the race window
            # between the caller's initial lookup and our callback being live.
            device = async_ble_device_from_address(self.hass, self._address, connectable=True)
            if device is not None:
                return device

            try:
                await asyncio.wait_for(future, timeout)
            except TimeoutError:
                return None
        finally:
            cancel()

        return async_ble_device_from_address(self.hass, self._address, connectable=True)

    async def _get_ble_client(self) -> PetkitBleClient | None:
        """Resolve the device and return a client, waiting briefly if needed.

        Diagnostic warnings are only emitted on *final* failure, so transient
        proxy contention that resolves within the grace window stays silent.
        """
        device = async_ble_device_from_address(self.hass, self._address, connectable=True)
        if device is None:
            _LOGGER.debug(
                "%s (%s) not immediately connectable, waiting up to %.0fs for advertisement",
                self._name,
                self._address,
                CONNECTABLE_WAIT_TIMEOUT,
            )
            device = await self._wait_for_connectable_device(CONNECTABLE_WAIT_TIMEOUT)
        if device is None:
            self._log_unreachable_diagnostics()
            return None
        time_sync_offset = self._config_entry.options.get(CONF_TIME_SYNC_OFFSET, DEFAULT_TIME_SYNC_OFFSET)
        return PetkitBleClient(
            device,
            time_sync_offset=int(time_sync_offset),
            now_fn=dt_util.now,
        )

    async def _async_update_data(self) -> PetkitFountainData:
        """Fetch the latest data from the fountain."""
        async with self._ble_lock:
            client = await self._get_ble_client()
            if client is None:
                raise UpdateFailed(f"Petkit fountain {self._name} ({self._address}) not reachable via Bluetooth")
            try:
                now = time.monotonic()
                if self.data is None or _full_poll_due(self._last_full_poll, now):
                    data = await client.async_poll(self._alias, self._secret, initial_mode=self._mode_cache)
                    self._last_full_poll = time.monotonic()
                else:
                    data = await client.async_poll_state(self._alias, self._secret, self.data)
            except Exception as exc:
                raise UpdateFailed(f"Error communicating with {self._name}: {exc}") from exc
            self._reconcile_settings(data)

            self.update_interval = timedelta(seconds=_poll_interval_for(data))

            _LOGGER.debug(
                "Polled %s: power=%s mode=%s firmware=%s", self._name, data.power_status, data.mode, data.firmware
            )

            # Diagnostic: log changed bytes between consecutive CMD 210 polls.
            # Only emitted when DEBUG logging is enabled. For CTW3, skip the
            # noisy uptime/tick bytes 9..18 so the diff highlights semantic
            # changes such as pet-detection events (issue #65). For W4/W5/CTW2
            # the payload is only 12 bytes long and indices 9..11 carry
            # meaningful state (pump_runtime tail, filter_percent,
            # running_status) so we must not suppress them.
            if _LOGGER.isEnabledFor(logging.DEBUG) and data.raw_state:
                diff = _diff_state_bytes(
                    self._prev_raw_state,
                    data.raw_state,
                    noisy=_CTW3_NOISE_BYTES if data.is_ctw3 else frozenset(),
                )
                if diff:
                    _LOGGER.debug(
                        "CMD 210 state diff for %s: %s",
                        self._name,
                        " ".join(f"byte[{i}]=0x{old:02x}->0x{new:02x}" for i, old, new in diff),
                    )
                self._prev_raw_state = data.raw_state

            self._mode_cache = _reconcile_mode_into(data, self._mode_cache, self._mode_store)

            # Self-heal persistence: if the BLE client inferred a corrected alias
            # from the CMD 210 payload (e.g. when the original entry stored a MAC
            # as CONF_MODEL), persist the corrected alias to the config entry so
            # subsequent polls — and any switch/select writes — use the correct
            # device model immediately.
            if data.alias and data.alias != self._alias and data.alias in KNOWN_ALIASES:
                _LOGGER.warning(
                    "Auto-correcting stored model for %s (%s): %r → %r. Persisting to config entry.",
                    self._name,
                    self._address,
                    self._alias,
                    data.alias,
                )
                self._alias = data.alias
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={**self._config_entry.data, CONF_MODEL: data.alias},
                )

            # Track drink events. Counter resets daily and persists across
            # restarts. See ``_track_drink_event`` for full rationale.
            await self._track_drink_event(data)

            # Apply persistent cleaning guidance state
            _apply_clean_state_into(self._clean_state, data)

            # RSSI from the most recent BLE advertisement (no connection required)
            service_info = async_last_service_info(self.hass, self._address, connectable=False)
            if service_info is not None:
                data.rssi = service_info.rssi

            return data

    def _reconcile_settings(self, data: PetkitFountainData) -> None:
        """Reconcile the settings cache with a freshly polled data object.

        Each ``async_poll`` constructs a brand-new ``PetkitFountainData``, so
        any settings that were not refreshed by a CMD 211 response would
        revert to dataclass defaults — visibly flipping switches back in the
        UI and zeroing unrelated fields on the next CMD 221 write.
        """
        previous_cache = self._settings_cache.copy()
        self._warned_no_config = _reconcile_settings_into(
            data,
            self._settings_cache,
            warned=self._warned_no_config,
            name=self._name,
            address=self._address,
        )
        if self._settings_cache != previous_cache:
            self._schedule_settings_save()

    async def _async_send_command_locked(self, cmd: int, data: list[int]) -> bool:
        """Send a BLE command while the caller holds the poll lock."""
        client = await self._get_ble_client()
        if client is None:
            _LOGGER.warning(
                "Cannot send CMD %d: %s (%s) not reachable via Bluetooth",
                cmd,
                self._name,
                self._address,
            )
            return False
        return await client.async_send_command(cmd, data, self._alias, self._secret)

    async def async_send_command(self, cmd: int, data: list[int]) -> bool:
        """Send a single BLE command, serialised with the poll lock.

        Returns True on success, False if the device was not reachable or the
        command failed.
        """
        async with self._ble_lock:
            return await self._async_send_command_locked(cmd, data)

    async def async_probe_extended_dnd(self) -> None:
        """Probe generic CMD 216 support without changing device state."""
        async with self._ble_lock:
            data = self.data
            if data is None or data.is_ctw3:
                return

            client = await self._get_ble_client()
            if client is None:
                _LOGGER.warning(
                    "Cannot probe CMD 216: %s (%s) is not reachable",
                    self._name,
                    self._address,
                )
                return

            payload = await client.async_probe_extended_dnd(self._alias, self._secret)
            if payload is None:
                _LOGGER.info(
                    "Generic CMD 216 DND probe for %s returned no response",
                    self._name,
                )
                return

            try:
                config, slots = parse_extended_schedule_payload(payload)
            except ValueError as err:
                _LOGGER.info(
                    "Generic CMD 216 DND probe for %s returned unsupported payload (%d bytes, raw=%s): %s",
                    self._name,
                    len(payload),
                    payload.hex(),
                    err,
                )
                return

            _LOGGER.info(
                "Generic CMD 216 DND probe for %s succeeded: config=%d slots=%s raw=%s",
                self._name,
                config,
                slots,
                payload.hex(),
            )

    async def async_set_schedule_time(self, field_name: str, minutes: int) -> bool:
        """Update one CTW3 extended schedule field under the BLE lock."""
        if field_name not in _EXTENDED_SCHEDULE_FIELDS:
            return False

        async with self._ble_lock:
            data = self.data
            if data is None or not data.is_ctw3:
                return False

            is_light = field_name.startswith("led_")
            raw_field = "led_schedule_raw" if is_light else "dnd_schedule_raw"
            slots_field = "led_schedule" if is_light else "dnd_schedule"
            raw_schedule = getattr(data, raw_field)
            slots = getattr(data, slots_field)
            if not raw_schedule or not slots:
                _LOGGER.warning(
                    "Cannot set %s because CTW3 schedule read support is not confirmed",
                    field_name,
                )
                return False

            is_end = field_name.endswith("_off_minutes") or field_name == "dnd_end_minutes"
            encoded_minutes = 1440 if is_end and minutes == 0 else minutes
            try:
                payload = update_extended_schedule_payload(
                    raw_schedule,
                    start_minutes=None if is_end else encoded_minutes,
                    end_minutes=encoded_minutes if is_end else None,
                )
            except ValueError as err:
                _LOGGER.warning("Cannot update CTW3 schedule field %s: %s", field_name, err)
                return False

            command = CMD_WRITE_LIGHT_SCHEDULE if is_light else CMD_WRITE_DND_SCHEDULE
            if not await self._async_send_command_locked(command, payload):
                return False

            _config, updated_slots = parse_extended_schedule_payload(bytes(payload))
            setattr(data, raw_field, bytes(payload))
            setattr(data, slots_field, updated_slots)
            setattr(data, field_name, encoded_minutes)
            self._settings_cache[field_name] = encoded_minutes
            self._schedule_settings_save()
            self.async_set_updated_data(data)
            return True

    def _schedule_settings_save(self) -> None:
        """Schedule persisting the latest full settings snapshot."""
        try:
            self._settings_store.async_delay_save(lambda: self._settings_cache.copy(), 5.0)
        except Exception as exc:
            _LOGGER.debug("Failed to schedule settings store: %s", exc)

    @callback
    def apply_setting_optimistic(self, field: str, value: int) -> None:
        """Persist a CMD 221 write into the live data and the settings cache.

        Entities call this after a successful CMD 221 so that:
          1. The live ``coordinator.data`` reflects the new value immediately
             (so the UI does not flip back while waiting for the next poll).
          2. The cache survives the dataclass replacement performed by the
             next ``async_poll`` call. ``_async_update_data`` re-applies the
             cache when CMD 211 fails to populate the field naturally.

        ``async_set_updated_data`` is invoked so listeners (entities) refresh
        their state without waiting on a network round trip.
        """
        if field not in _SETTINGS_FIELDS:
            _LOGGER.debug("apply_setting_optimistic: unknown field %r ignored", field)
            return
        self._settings_cache[field] = value
        if self.data is not None:
            setattr(self.data, field, value)
            self.data.config_loaded = True
            self.async_set_updated_data(self.data)
        self._schedule_settings_save()

    @callback
    def apply_mode_optimistic(self, mode: int) -> None:
        """Persist a user-selected mode into the live data and cache."""
        if mode not in (MODE_NORMAL, MODE_SMART):
            _LOGGER.debug("apply_mode_optimistic: invalid mode %r ignored", mode)
            return
        if self._mode_cache != mode:
            _save_mode_state_into(self._mode_store, mode)
        self._mode_cache = mode
        if self.data is not None:
            self.data.mode = mode
            self.async_set_updated_data(self.data)
