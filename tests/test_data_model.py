"""Tests for PetkitFountainData calculated properties."""

from __future__ import annotations

import math

import pytest

from custom_components.petkit_ble.ble_client import PetkitBleClient, PetkitFountainData
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    ALIAS_W4X,
    ALIAS_W4XUVC,
    ALIAS_W5,
    ALIAS_W5C,
)


class TestIsCtw3:
    """Tests for is_ctw3 property."""

    def test_ctw3_alias(self) -> None:
        data = PetkitFountainData(alias=ALIAS_CTW3)
        assert data.is_ctw3 is True

    def test_non_ctw3_alias(self) -> None:
        data = PetkitFountainData(alias=ALIAS_W5)
        assert data.is_ctw3 is False

    def test_empty_alias(self) -> None:
        data = PetkitFountainData(alias="")
        assert data.is_ctw3 is False


class TestHasCapabilities:
    """Tests for has_battery and has_uvc properties."""

    def test_has_battery(self) -> None:
        assert PetkitFountainData(alias=ALIAS_CTW3).has_battery is True
        assert PetkitFountainData(alias=ALIAS_W4X).has_battery is False
        assert PetkitFountainData(alias=ALIAS_W5).has_battery is False

    def test_has_uvc(self) -> None:
        assert PetkitFountainData(alias=ALIAS_CTW3).has_uvc is True
        assert PetkitFountainData(alias=ALIAS_W4XUVC).has_uvc is True
        assert PetkitFountainData(alias=ALIAS_W4X).has_uvc is False
        assert PetkitFountainData(alias=ALIAS_W5).has_uvc is False

    def test_module_status_is_unknown_before_state_read(self) -> None:
        assert PetkitFountainData(alias=ALIAS_CTW3).module_status is None


class TestIsPumpRunning:
    """Tests for is_pump_running property."""

    def test_running(self) -> None:
        data = PetkitFountainData(running_status=1)
        assert data.is_pump_running is True

    def test_not_running(self) -> None:
        data = PetkitFountainData(running_status=0)
        assert data.is_pump_running is False


class TestModeDefault:
    """Tests for the default mode value."""

    def test_default_is_unknown(self) -> None:
        data = PetkitFountainData()
        assert data.mode == 0


class TestIsOnAcPower:
    """Tests for is_on_ac_power property."""

    def test_ac_only_model_always_on_ac(self) -> None:
        """AC-only models (non-CTW3) are always mains-powered regardless of electric_status."""
        data = PetkitFountainData(alias=ALIAS_W5, electric_status=0)
        assert data.is_on_ac_power is True

    def test_ctw3_on_ac_while_charging(self) -> None:
        """CTW3 with electric_status == 1 is on AC while charging."""
        data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=1)
        assert data.is_on_ac_power is True

    def test_ctw3_on_ac_with_full_battery(self) -> None:
        """CTW3 with electric_status == 2 is on AC with a full battery."""
        data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=2)
        assert data.is_on_ac_power is True

    def test_ctw3_on_battery(self) -> None:
        """CTW3 with electric_status == 0 is on battery."""
        data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=0)
        assert data.is_on_ac_power is False


class TestPowerW:
    """Tests for power_w property."""

    def test_running_on_ac_default(self) -> None:
        """Pump running on AC → default coefficient (0.75 W)."""
        data = PetkitFountainData(alias=ALIAS_W5, running_status=1)
        assert data.power_w == pytest.approx(0.75)

    def test_running_on_ac_w5c(self) -> None:
        """W5C uses its specific coefficient (0.182 W)."""
        data = PetkitFountainData(alias=ALIAS_W5C, running_status=1)
        assert data.power_w == pytest.approx(0.182)

    def test_not_running(self) -> None:
        """Pump idle → 0 W even on AC."""
        data = PetkitFountainData(alias=ALIAS_W5, running_status=0)
        assert data.power_w == 0.0

    def test_ctw3_on_battery(self) -> None:
        """CTW3 running on battery (electric_status == 0) → 0 W from the mains."""
        data = PetkitFountainData(alias=ALIAS_CTW3, running_status=1, electric_status=0)
        assert data.power_w == 0.0

    def test_ctw3_running_on_ac_while_charging(self) -> None:
        """CTW3 running on AC while charging → default coefficient."""
        data = PetkitFountainData(alias=ALIAS_CTW3, running_status=1, electric_status=1)
        assert data.power_w == pytest.approx(0.75)

    def test_ctw3_running_on_ac(self) -> None:
        """CTW3 running on AC → default coefficient."""
        data = PetkitFountainData(alias=ALIAS_CTW3, running_status=1, electric_status=2)
        assert data.power_w == pytest.approx(0.75)


class TestFilterDaysRemaining:
    """Tests for filter_days_remaining property."""

    def test_unknown_mode_uses_normal_calculation(self) -> None:
        """Raw mode 0 is treated like Normal for filter-life estimates."""
        data = PetkitFountainData(mode=0, filter_percent=80)
        expected = math.ceil(80 / 100 * 60)
        assert data.filter_days_remaining == expected

    def test_normal_mode_full(self) -> None:
        """100% filter in normal mode → ceil(1.0 * 60) = 60 days."""
        data = PetkitFountainData(mode=1, filter_percent=100)
        assert data.filter_days_remaining == 60

    def test_normal_mode_half(self) -> None:
        """50% filter in normal mode → ceil(0.5 * 60) = 30 days."""
        data = PetkitFountainData(mode=1, filter_percent=50)
        assert data.filter_days_remaining == 30

    def test_smart_mode(self) -> None:
        """Smart mode with on=5, off=10 → ceil((pct/100 * 30) * (5+10) / 5)."""
        data = PetkitFountainData(mode=2, filter_percent=100, smart_time_on=5, smart_time_off=10)
        expected = math.ceil((100 / 100 * 30) * (5 + 10) / 5)
        assert data.filter_days_remaining == expected

    def test_smart_mode_zero_on(self) -> None:
        """Smart mode with on=0 falls back to normal calculation."""
        data = PetkitFountainData(mode=2, filter_percent=80, smart_time_on=0, smart_time_off=10)
        expected = math.ceil(80 / 100 * 60)
        assert data.filter_days_remaining == expected


class TestWaterPurifiedToday:
    """Tests for water_purified_today_liters property."""

    def test_default_alias(self) -> None:
        """Default alias uses default flow rate and divisor."""
        data = PetkitFountainData(alias=ALIAS_W5, pump_runtime_today=3600)
        result = data.water_purified_today_liters
        # flow_rate=1.5, divisor=2.0 → (1.5 * 3600 / 60) / 2.0 = 45.0
        assert result == pytest.approx(45.0)

    def test_w5c_alias(self) -> None:
        """W5C has specific flow rate and divisor."""
        data = PetkitFountainData(alias=ALIAS_W5C, pump_runtime_today=3600)
        result = data.water_purified_today_liters
        # flow_rate=1.3, divisor=1.0 → (1.3 * 3600 / 60) / 1.0 = 78.0
        assert result == pytest.approx(78.0)

    def test_ctw3_alias(self) -> None:
        """CTW3 has a divisor of 3.0."""
        data = PetkitFountainData(alias=ALIAS_CTW3, pump_runtime_today=1800)
        result = data.water_purified_today_liters
        # flow_rate=1.5, divisor=3.0 → (1.5 * 1800 / 60) / 3.0 = 15.0
        assert result == pytest.approx(15.0)

    def test_zero_runtime(self) -> None:
        data = PetkitFountainData(alias=ALIAS_W5, pump_runtime_today=0)
        assert data.water_purified_today_liters == 0.0


class TestEnergyTodayKwh:
    """Tests for energy_today_kwh property."""

    def test_default(self) -> None:
        """Default power coefficient is 0.75 W."""
        data = PetkitFountainData(alias=ALIAS_W5, pump_runtime_today=3600)
        # 0.75 * 3600 / 3600 / 1000 = 0.00075
        assert data.energy_today_kwh == pytest.approx(0.00075)

    def test_w5c(self) -> None:
        """W5C power coefficient is 0.182 W."""
        data = PetkitFountainData(alias=ALIAS_W5C, pump_runtime_today=3600)
        assert data.energy_today_kwh == pytest.approx(0.182 * 3600 / 3600 / 1000)


class TestStateParsers:
    """Tests for state payload parsers."""

    def test_parse_state_ctw3(self, sample_ctw3_state_payload: bytes) -> None:
        """Parse a CTW3 state payload and verify all fields."""
        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_state_ctw3(data, sample_ctw3_state_payload)

        assert data.power_status == 1
        assert data.suspend_status == 0
        assert data.mode == 2
        assert data.electric_status == 2
        assert data.pump_runtime == 3600
        assert data.filter_percent == 80
        assert data.running_status == 1
        assert data.pump_runtime_today == 1800
        assert data.detect_status == 1
        assert data.battery_percent == 85
        assert data.module_status == 0x01

    def test_parse_state_ctw3_latches_mode_when_zero(self, sample_ctw3_state_payload: bytes) -> None:
        """If the device reports mode=0 (e.g. smart-mode sleep), keep last mode.

        Regression test for issue #57: the CTW3 firmware can transiently report
        mode=0 during the smart-mode sleep phase. Treating that literally caused
        the HA mode select to flip to "Normal" and subsequent power-switch
        toggles to drop the device out of smart mode.
        """
        buf = bytearray(sample_ctw3_state_payload)
        buf[2] = 0  # device reports unknown mode
        data = PetkitFountainData(alias=ALIAS_CTW3, mode=2)  # last known: smart
        PetkitBleClient._parse_state_ctw3(data, bytes(buf))
        assert data.mode == 2  # latched, not overwritten with 0

    def test_parse_state_ctw3_accepts_valid_mode_change(self, sample_ctw3_state_payload: bytes) -> None:
        """A valid mode value (1 or 2) from the device must still update."""
        buf = bytearray(sample_ctw3_state_payload)
        buf[2] = 1  # device reports normal
        data = PetkitFountainData(alias=ALIAS_CTW3, mode=2)
        PetkitBleClient._parse_state_ctw3(data, bytes(buf))
        assert data.mode == 1

    def test_parse_state_ctw3_captures_state_tail_when_30_bytes(self) -> None:
        """30-byte CTW3 payload populates state_tail and raw_state.

        The ground-truth log captured for issue #65 contains 30-byte frames
        whose trailing four bytes (26..29) are not yet decoded but vary
        between idle and post-drink samples — see plan.md.
        """
        # Synthesised from real CTW3 fw 111 frame at 12:14:57:
        # raw=01010102000000000000245787080100009b3d00141a10736400c506be06
        raw = bytes.fromhex("01010102000000000000245787080100009b3d00141a10736400c506be06")
        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_state_ctw3(data, raw)
        assert data.raw_state == raw
        assert data.state_tail == bytes.fromhex("c506be06")
        # All previously-known fields keep their meaning
        assert data.power_status == 1
        assert data.battery_percent == 100
        assert data.filter_percent == 8

    def test_parse_state_ctw3_state_tail_empty_for_26_byte_payload(self, sample_ctw3_state_payload: bytes) -> None:
        """Older CTW3 firmware returns 26 bytes with no trailing tail."""
        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_state_ctw3(data, sample_ctw3_state_payload)
        assert data.raw_state == sample_ctw3_state_payload
        assert data.state_tail == b""

    def test_parse_state_ctw3_normalises_detect_status_value_2(self) -> None:
        """CTW3 fw 111 emits ``0x02`` for "pet detected", not ``0x01``.

        Regression test for issue #65: captured at 13:59:08 in
        ``Logs/home-assistant_petkit_ble_2026-05-01T12-01-29.952Z.log`` while
        the cat was visibly drinking. Without normalisation the drink-event
        counter never increments because it requires a strict 0 → 1 transition.
        """
        raw = bytes.fromhex("01010102000000000000246fe907010000b39f02141a10766400c5068508")
        assert raw[19] == 0x02  # the smoking gun

        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_state_ctw3(data, raw)

        assert data.detect_status == 1, "detect_status must be normalised to 0/1; raw byte 19 was 0x02"

    def test_parse_state_ctw3_detect_status_zero_when_clear(self) -> None:
        """Counterpart of the above: byte 19 = 0x00 → detect_status stays 0.

        Captured at 14:00:17 (just after the cat moved away) — the
        ``0x02 -> 0x00`` transition on byte 19 is what the binary sensor
        observes when the device clears the detection flag.
        """
        raw = bytes.fromhex("0101010200000000000024702f07010000b3e500141410736400c506c706")
        assert raw[19] == 0x00

        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_state_ctw3(data, raw)

        assert data.detect_status == 0

    def test_parse_state_generic_does_not_set_state_tail(self, sample_generic_state_payload: bytes) -> None:
        """Non-CTW3 payloads never populate the CTW3-specific tail."""
        data = PetkitFountainData(alias=ALIAS_W5)
        PetkitBleClient._parse_state_generic(data, sample_generic_state_payload)
        assert data.raw_state == sample_generic_state_payload
        assert data.state_tail == b""

    def test_parse_state_generic(self, sample_generic_state_payload: bytes) -> None:
        """Parse a generic state payload and verify fields."""
        data = PetkitFountainData(alias=ALIAS_W5)
        PetkitBleClient._parse_state_generic(data, sample_generic_state_payload)

        assert data.power_status == 1
        assert data.mode == 1
        assert data.pump_runtime == 7200
        assert data.filter_percent == 60
        assert data.running_status == 0
        assert data.pump_runtime_today == 900
        assert data.smart_time_on == 5
        assert data.smart_time_off == 10

    def test_parse_config_generic(self) -> None:
        """Parse a generic CMD 211 config payload."""
        import struct

        buf = bytearray(14)
        buf[0] = 5  # smart_work
        buf[1] = 10  # smart_sleep
        buf[2] = 1  # led_switch
        buf[3] = 7  # led_brightness
        struct.pack_into(">H", buf, 4, 480)  # led_on_minutes
        struct.pack_into(">H", buf, 6, 1320)  # led_off_minutes
        buf[8] = 1  # dnd_enabled
        struct.pack_into(">H", buf, 9, 1380)  # dnd_start
        struct.pack_into(">H", buf, 11, 420)  # dnd_end
        buf[13] = 1  # child_lock

        data = PetkitFountainData(alias=ALIAS_W5)
        PetkitBleClient._parse_config_generic(data, bytes(buf))

        assert data.smart_time_on == 5
        assert data.smart_time_off == 10
        assert data.led_switch == 1
        assert data.led_brightness == 7
        assert data.led_on_minutes == 480
        assert data.led_off_minutes == 1320
        assert data.do_not_disturb_switch == 1
        assert data.dnd_start_minutes == 1380
        assert data.dnd_end_minutes == 420
        assert data.is_locked == 1

    @pytest.mark.asyncio
    async def test_parse_config_ctw3(self) -> None:
        """Parse a CTW3 CMD 211 config payload."""
        import struct

        buf = bytearray(10)
        buf[0] = 3  # smart_work
        buf[1] = 7  # smart_sleep
        struct.pack_into(">H", buf, 2, 300)  # battery_work_time
        struct.pack_into(">H", buf, 4, 600)  # battery_sleep_time
        buf[6] = 1  # led_switch
        buf[7] = 5  # led_brightness
        buf[8] = 1  # dnd_enabled
        buf[9] = 0  # child_lock

        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_config_ctw3(data, bytes(buf))

        assert data.smart_time_on == 3
        assert data.smart_time_off == 7
        assert data.battery_work_time == 300
        assert data.battery_sleep_time == 600
        assert data.led_switch == 1
        assert data.led_brightness == 5
        assert data.do_not_disturb_switch == 1
        assert data.is_locked == 0


class TestDrinkEventCount:
    """Tests for drink_event_count field."""

    def test_default_zero(self) -> None:
        data = PetkitFountainData()
        assert data.drink_event_count == 0

    def test_can_be_set(self) -> None:
        data = PetkitFountainData(drink_event_count=5)
        assert data.drink_event_count == 5
