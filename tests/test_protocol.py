"""Tests for the Petkit BLE protocol module."""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import (
    PetkitBleClient,
    PetkitFountainData,
)
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    FRAME_END,
    FRAME_HEADER,
    PETKIT_EPOCH_OFFSET,
)
from custom_components.petkit_ble.protocol import (
    DeviceReplyMissing,
    auth_accepted,
    build_change_mode_payload,
    build_ctw3_mode_payload,
    build_ctw3_select_mode_payload,
    build_full_settings_payload,
    build_init_payload,
    build_settings_payload_ctw3,
    build_settings_payload_generic,
    build_time_sync_payload,
    normalize_device_secret,
    parse_device_id,
    parse_extended_schedule_payload,
    require_device_id,
    update_extended_schedule_payload,
)


class TestBuildTimeSyncPayload:
    """Tests for build_time_sync_payload."""

    def test_payload_length(self) -> None:
        """Payload must be exactly 6 bytes."""
        result = build_time_sync_payload()
        assert len(result) == 6

    def test_first_byte_zero(self) -> None:
        """First byte is always 0."""
        result = build_time_sync_payload()
        assert result[0] == 0

    def test_timezone_byte_utc(self) -> None:
        """Timezone byte is UTC offset + 12, so UTC encodes as 12."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        assert build_time_sync_payload(now)[5] == 12

    def test_timezone_byte_cet(self) -> None:
        """CET (UTC+1) encodes as 13."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone(timedelta(hours=1)))
        assert build_time_sync_payload(now)[5] == 13

    def test_timezone_byte_cest(self) -> None:
        """CEST (UTC+2, summer time) encodes as 14."""
        now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone(timedelta(hours=2)))
        assert build_time_sync_payload(now)[5] == 14

    def test_timezone_byte_negative_offset(self) -> None:
        """US Eastern (UTC-5) encodes as 7."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
        assert build_time_sync_payload(now)[5] == 7

    def test_timezone_byte_clamped(self) -> None:
        """Offsets outside UTC-12..UTC+14 are clamped to 0..26."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone(timedelta(hours=-13)))
        assert build_time_sync_payload(now)[5] == 0

    def test_naive_datetime_uses_system_local(self) -> None:
        """Naive or missing datetime falls back to a valid system-local offset."""
        assert 0 <= build_time_sync_payload()[5] <= 26
        assert 0 <= build_time_sync_payload(datetime(2026, 1, 15, 12, 0))[5] <= 26

    def test_seconds_encoding(self) -> None:
        """Middle 4 bytes encode seconds since Petkit epoch (UTC), big-endian."""
        now = datetime.fromtimestamp(PETKIT_EPOCH_OFFSET + 0x01020304, tz=UTC)
        result = build_time_sync_payload(now)
        assert result[1:5] == [0x01, 0x02, 0x03, 0x04]

    def test_seconds_independent_of_timezone(self) -> None:
        """The same instant yields the same seconds regardless of timezone."""
        instant = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        local = instant.astimezone(timezone(timedelta(hours=2)))
        assert build_time_sync_payload(instant)[1:5] == build_time_sync_payload(local)[1:5]

    @pytest.mark.parametrize(
        ("offset_minutes", "expected_tz_byte", "timestamp_adjustment"),
        [
            (330, 18, -1800),
            (345, 18, -900),
            (-210, 8, 1800),
        ],
    )
    def test_fractional_timezone_preserves_local_time(
        self,
        offset_minutes: int,
        expected_tz_byte: int,
        timestamp_adjustment: int,
    ) -> None:
        """The timestamp compensates when the protocol rounds a fractional offset."""
        now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone(timedelta(minutes=offset_minutes)))
        payload = build_time_sync_payload(now)
        expected_seconds = int(now.timestamp()) - PETKIT_EPOCH_OFFSET + timestamp_adjustment

        assert payload[1:5] == list(expected_seconds.to_bytes(4, "big"))
        assert payload[5] == expected_tz_byte

    def test_time_sync_offset(self) -> None:
        """A positive offset advances the timestamp sent to the device."""
        now = datetime.fromtimestamp(PETKIT_EPOCH_OFFSET + 0x01020304, tz=UTC)
        result = build_time_sync_payload(now, 14_400)
        assert result[1:5] == list((0x01020304 + 14_400).to_bytes(4, "big"))

    def test_default_time_sync_offset_preserves_timestamp(self) -> None:
        """An omitted offset preserves the existing timestamp payload."""
        now = datetime.fromtimestamp(PETKIT_EPOCH_OFFSET + 0x01020304, tz=UTC)
        assert build_time_sync_payload(now) == build_time_sync_payload(now, 0)

    def test_negative_time_sync_offset(self) -> None:
        """A negative offset moves the device timestamp backwards."""
        now = datetime.fromtimestamp(PETKIT_EPOCH_OFFSET + 0x01020304, tz=UTC)
        result = build_time_sync_payload(now, -3_600)
        assert result[1:5] == list((0x01020304 - 3_600).to_bytes(4, "big"))


class TestExtendedSchedulePayload:
    """Tests for CTW3 schedule probe response parsing."""

    def test_empty_schedule(self) -> None:
        assert parse_extended_schedule_payload(b"\x01\x00\x00\x00\x00\x00") == (1, ())

    def test_multiple_slots(self) -> None:
        payload = bytes.fromhex("010200000000012c0244000348059f00")
        assert parse_extended_schedule_payload(payload) == (1, ((300, 580), (840, 1439)))

    def test_end_of_day_sentinel(self) -> None:
        payload = bytes.fromhex("000100000000000005a0ff")
        assert parse_extended_schedule_payload(payload) == (0, ((0, 1440),))

    def test_update_preserves_other_slots_and_reserved_bytes(self) -> None:
        payload = bytes.fromhex("010200000000012c024400034801a4ff")
        updated = update_extended_schedule_payload(payload, slot_index=0, start_minutes=360)
        assert updated == list(bytes.fromhex("0102000000000168024400034801a4ff"))

    @pytest.mark.parametrize(
        "payload",
        [
            b"",
            bytes(5),
            b"\x01\x01\x00\x00\x00\x00",
            bytes.fromhex("01010000000005a0012c00"),
            bytes.fromhex("01010000000005a1007b00"),
        ],
    )
    def test_rejects_invalid_schedule_payload(self, payload: bytes) -> None:
        with pytest.raises(ValueError):
            parse_extended_schedule_payload(payload)


class TestBuildInitPayload:
    """Tests for build_init_payload."""

    def test_payload_length(self) -> None:
        """Payload must be 16 bytes (8 device_id + 8 secret)."""
        result = build_init_payload(0, bytes(8))
        assert len(result) == 16

    def test_device_id_encoding(self) -> None:
        """Device ID is packed big-endian as an unsigned 64-bit int."""
        result = build_init_payload(12345, b"\x01\x02\x03\x04\x05\x06\x07\x08")
        id_bytes = bytes(result[:8])
        device_id = struct.unpack(">Q", id_bytes)[0]
        assert device_id == 12345

    def test_secret_included(self) -> None:
        """Secret bytes appear in positions 8-15."""
        secret = b"\xaa\xbb\xcc\xdd\xee\xff\x11\x22"
        result = build_init_payload(0, secret)
        assert bytes(result[8:16]) == secret

    def test_short_secret_padded(self) -> None:
        """A short secret is right-padded with zeros."""
        result = build_init_payload(0, b"\x01\x02\x03")
        assert bytes(result[8:16]) == b"\x01\x02\x03\x00\x00\x00\x00\x00"


class TestParseDeviceId:
    """Tests for parse_device_id and its round-trip with build_init_payload."""

    def test_zero_for_short_payload(self) -> None:
        """A payload shorter than 8 bytes reads as uninitialised (0)."""
        assert parse_device_id(b"\x01\x02\x03") == 0

    def test_zero_device_id(self) -> None:
        """All-zero id bytes mean the device is uninitialised."""
        assert parse_device_id(bytes(8) + b"SERIAL") == 0

    def test_big_endian_read(self) -> None:
        """The 8 id bytes are read big-endian."""
        assert parse_device_id(b"\x00\x00\x00\x00\x00\x00\x30\x39") == 0x3039

    def test_roundtrip_with_build_init_payload(self) -> None:
        """Re-pairing must send back the device's own id bytes verbatim.

        parse_device_id and build_init_payload must agree on byte order, else a
        non-zero device id would be byte-swapped on re-init (issue #75).
        """
        raw_id = b"\x12\x34\x56\x78\x9a\xbc\xde\xf0"
        payload = raw_id + b"SN-12345"
        device_id = parse_device_id(payload)
        rebuilt = build_init_payload(device_id, b"\xaa" * 8)
        assert bytes(rebuilt[:8]) == raw_id


class TestBuildSettingsPayloadGeneric:
    """Tests for build_settings_payload_generic."""

    def test_payload_length(self) -> None:
        """Generic settings payload is 14 bytes."""
        result = build_settings_payload_generic(5, 10)
        assert len(result) == 14

    def test_field_positions(self) -> None:
        """Verify each field is at the correct position."""
        result = build_settings_payload_generic(
            smart_work=5,
            smart_sleep=10,
            led_switch=1,
            led_brightness=7,
            led_on_minutes=480,  # 08:00
            led_off_minutes=1320,  # 22:00
            dnd_enabled=1,
            dnd_start_minutes=1380,  # 23:00
            dnd_end_minutes=420,  # 07:00
            child_lock=1,
        )
        assert result[0] == 5  # smart_work
        assert result[1] == 10  # smart_sleep
        assert result[2] == 1  # led_switch
        assert result[3] == 7  # led_brightness
        # led_on_minutes = 480 = 0x01E0
        assert result[4] == 0x01
        assert result[5] == 0xE0
        # led_off_minutes = 1320 = 0x0528
        assert result[6] == 0x05
        assert result[7] == 0x28
        assert result[8] == 1  # dnd_enabled
        # dnd_start = 1380 = 0x0564
        assert result[9] == 0x05
        assert result[10] == 0x64
        # dnd_end = 420 = 0x01A4
        assert result[11] == 0x01
        assert result[12] == 0xA4
        assert result[13] == 1  # child_lock


class TestBuildSettingsPayloadCTW3:
    """Tests for build_settings_payload_ctw3."""

    def test_payload_length(self) -> None:
        """CTW3 settings payload is 12 bytes."""
        result = build_settings_payload_ctw3(5, 10)
        assert len(result) == 12

    def test_field_positions(self) -> None:
        """Verify each field is at the correct position."""
        result = build_settings_payload_ctw3(
            smart_work=5,
            smart_sleep=10,
            battery_work_time=300,
            battery_sleep_time=600,
            led_switch=1,
            led_brightness=8,
            dnd_enabled=1,
            child_lock=1,
            smart_inductive_switch=1,
            battery_inductive_switch=0,
        )
        assert result[0] == 5
        assert result[1] == 10
        # battery_work_time = 300 = 0x012C
        assert result[2] == 0x01
        assert result[3] == 0x2C
        # battery_sleep_time = 600 = 0x0258
        assert result[4] == 0x02
        assert result[5] == 0x58
        assert result[6] == 1  # led_switch
        assert result[7] == 8  # led_brightness
        assert result[8] == 1  # dnd_enabled
        assert result[9] == 1  # child_lock
        assert result[10] == 1  # smart_inductive_switch
        assert result[11] == 0  # battery_inductive_switch

    def test_full_settings_payload_preserves_inductive_switches(self) -> None:
        """Updating another setting must preserve both CTW3 detection flags."""
        data = PetkitFountainData(
            alias=ALIAS_CTW3,
            smart_inductive_switch=1,
            battery_inductive_switch=1,
        )

        result = build_full_settings_payload(data, led_brightness=5)

        assert result[10:12] == [1, 1]

    def test_full_settings_payload_requires_known_inductive_switches(self) -> None:
        """Never build CMD 221 with default values for unknown CTW3 flags."""
        data = PetkitFountainData(alias=ALIAS_CTW3, smart_inductive_switch=1)

        assert build_full_settings_payload(data, led_brightness=5) is None

    def test_config_parser_reads_inductive_switches(self) -> None:
        """CMD 211 bytes 10 and 11 contain the CTW3 detection settings."""
        data = PetkitFountainData(alias=ALIAS_CTW3)
        payload = bytes([5, 10, 0, 60, 0, 30, 1, 5, 0, 0, 1, 1])

        PetkitBleClient._parse_config_ctw3(data, payload)

        assert data.smart_inductive_switch == 1
        assert data.battery_inductive_switch == 1

    def test_config_parser_keeps_missing_inductive_switches_unknown(self) -> None:
        """A short CMD 211 response must not imply missing flag values are zero."""
        data = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_config_ctw3(data, bytes([5, 10, 0, 60, 0, 30, 1, 5, 0, 0]))

        assert data.config_loaded is True
        assert data.smart_inductive_switch is None
        assert data.battery_inductive_switch is None

        partial = PetkitFountainData(alias=ALIAS_CTW3)
        PetkitBleClient._parse_config_ctw3(partial, bytes([5, 10, 0, 60, 0, 30, 1, 5, 0, 0, 1]))

        assert partial.smart_inductive_switch == 1
        assert partial.battery_inductive_switch is None

    def test_real_device_payload_decoding(self) -> None:
        """Regression: payloads captured from a real CTW3.

        Confirmed byte order matching Issue #114:
        payload[6] = led_switch, payload[7] = led_brightness.
        """
        cases = [
            # (led_switch, led_brightness, expected payload[6..11])
            (1, 1, [1, 1, 0, 0, 0, 0]),
            (0, 5, [0, 5, 0, 0, 0, 0]),
            (1, 8, [1, 8, 0, 0, 0, 0]),
            (1, 9, [1, 9, 0, 0, 0, 0]),
            (0, 8, [0, 8, 0, 0, 0, 0]),
        ]
        for led_switch, led_brightness, expected_tail in cases:
            payload = build_settings_payload_ctw3(
                smart_work=0,
                smart_sleep=0,
                led_switch=led_switch,
                led_brightness=led_brightness,
                dnd_enabled=0,
                child_lock=0,
            )
            assert payload[6:12] == expected_tail, (
                f"led_switch={led_switch}, brightness={led_brightness}: got {payload[6:12]}, expected {expected_tail}"
            )


class TestParseConfigCtw3:
    """Round-trip tests for _parse_config_ctw3.

    Real-device CMD 211 payloads are not available (CTW3 fw 111 never
    replies), so we synthesise payloads identical to what
    build_settings_payload_ctw3 emits and verify the parser populates the
    matching fields. This pins parser/builder symmetry.
    """

    def test_roundtrip_real_device_sequence(self) -> None:
        """Captured user actions (LED on -> brightness changes -> LED off)."""
        from custom_components.petkit_ble.ble_client import (
            PetkitBleClient,
            PetkitFountainData,
        )

        cases = [
            (1, 1),
            (0, 5),
            (1, 8),
            (1, 9),
            (0, 8),
        ]
        for led_switch, led_brightness in cases:
            payload = bytes(
                build_settings_payload_ctw3(
                    smart_work=0,
                    smart_sleep=0,
                    led_switch=led_switch,
                    led_brightness=led_brightness,
                    dnd_enabled=0,
                    child_lock=0,
                )
            )
            data = PetkitFountainData(alias="CTW3")
            PetkitBleClient._parse_config_ctw3(data, payload)
            assert data.led_switch == led_switch
            assert data.led_brightness == led_brightness
            assert data.do_not_disturb_switch == 0
            assert data.is_locked == 0

    def test_roundtrip_with_dnd_and_lock(self) -> None:
        """All four boolean-ish fields round-trip through builder + parser."""
        from custom_components.petkit_ble.ble_client import (
            PetkitBleClient,
            PetkitFountainData,
        )

        payload = bytes(
            build_settings_payload_ctw3(
                smart_work=7,
                smart_sleep=11,
                battery_work_time=300,
                battery_sleep_time=600,
                led_switch=1,
                led_brightness=6,
                dnd_enabled=1,
                child_lock=1,
                smart_inductive_switch=1,
                battery_inductive_switch=1,
            )
        )
        data = PetkitFountainData(alias="CTW3")
        PetkitBleClient._parse_config_ctw3(data, payload)
        assert data.smart_time_on == 7
        assert data.smart_time_off == 11
        assert data.battery_work_time == 300
        assert data.battery_sleep_time == 600
        assert data.do_not_disturb_switch == 1
        assert data.led_switch == 1
        assert data.led_brightness == 6
        assert data.is_locked == 1
        assert data.smart_inductive_switch == 1
        assert data.battery_inductive_switch == 1
        assert data.config_loaded is True


class TestBuildModePayload:
    """Tests for mode payload builders."""

    def test_w5_mode_payload(self) -> None:
        """W5 mode payload is [power, mode]."""
        assert build_change_mode_payload(1, 1) == [1, 1]
        assert build_change_mode_payload(1, 2) == [1, 2]
        assert build_change_mode_payload(0, 1) == [0, 1]

    def test_ctw3_mode_payload(self) -> None:
        """CTW3 mode payload is [power, suspend, mode]."""
        assert build_ctw3_mode_payload(1, 0, 2) == [1, 0, 2]
        # When power=0, suspend is forced to 0 regardless of the argument passed
        assert build_ctw3_mode_payload(0, 1, 1) == [0, 0, 1]


class TestBuildCtw3SelectModePayload:
    """Tests for build_ctw3_select_mode_payload (regression for issue #54).

    Selecting a mode in HA must always send power=1, regardless of the cached
    ``power_status``. Otherwise Smart->Normal can silently send [0, 0, 1] and
    leave the pump off when byte[0] of CMD 210 was momentarily 0 during the
    smart-mode sleep cycle.
    """

    def test_select_normal_always_sends_power_on_with_suspend(self) -> None:
        """Selecting Normal => [1, 1, 1] (power on, pump active)."""
        assert build_ctw3_select_mode_payload(1) == [1, 1, 1]

    def test_select_smart_keeps_pump_running(self) -> None:
        """Selecting Smart => [1, 1, 2]; suspend=0 would leave the fountain suspended."""
        assert build_ctw3_select_mode_payload(2) == [1, 1, 2]


class TestFrameFormat:
    """Tests for frame building via PetkitBleClient."""

    def test_build_frame(self) -> None:
        """Frame has correct header, metadata, payload, and end marker."""
        # Create client with a mock BLE device
        from unittest.mock import MagicMock

        from custom_components.petkit_ble.ble_client import PetkitBleClient

        client = PetkitBleClient(MagicMock())
        frame = client._build_frame(cmd=210, type_=1, seq=0, data=[0x01, 0x02])

        assert frame[:3] == FRAME_HEADER
        assert frame[3] == 210  # cmd
        assert frame[4] == 1  # type
        assert frame[5] == 0  # seq
        assert frame[6] == 2  # data_len
        assert frame[7] == 0x00  # reserved
        assert frame[8] == 0x01  # payload[0]
        assert frame[9] == 0x02  # payload[1]
        assert frame[10] == FRAME_END

    def test_parse_frame_roundtrip(self) -> None:
        """A built frame should parse back correctly."""
        from unittest.mock import MagicMock

        from custom_components.petkit_ble.ble_client import PetkitBleClient

        client = PetkitBleClient(MagicMock())
        frame = client._build_frame(cmd=84, type_=1, seq=5, data=[10, 20, 30])
        result = client._parse_frame(frame)
        assert result is not None
        cmd, type_, seq, payload = result
        assert cmd == 84
        assert type_ == 1
        assert seq == 5
        assert payload == bytes([10, 20, 30])

    def test_parse_frame_invalid_short(self) -> None:
        """Too-short frames return None."""
        from unittest.mock import MagicMock

        from custom_components.petkit_ble.ble_client import PetkitBleClient

        client = PetkitBleClient(MagicMock())
        assert client._parse_frame(b"\xfa\xfc") is None

    def test_parse_frame_invalid_header(self) -> None:
        """Frames with wrong header return None."""
        from unittest.mock import MagicMock

        from custom_components.petkit_ble.ble_client import PetkitBleClient

        client = PetkitBleClient(MagicMock())
        frame = bytes([0x00, 0x00, 0x00, 210, 1, 0, 0, 0, FRAME_END])
        assert client._parse_frame(frame) is None


class TestNormalizeDeviceSecret:
    """Guard: a Petkit-issued 6-byte secret must be LEFT-padded to 8 bytes.

    Petkit's servers issue a 6-byte secret (12 hex chars). This repo's own
    secrets are a full 8 bytes and get right-padded by build_init_payload, so
    reusing that convention for a Petkit-issued secret produces a payload the
    device rejects.
    """

    def test_six_byte_secret_is_left_padded(self) -> None:
        assert normalize_device_secret("1a2b3c4d5e6f") == bytes.fromhex("00001a2b3c4d5e6f")

    def test_right_padding_is_a_different_payload(self) -> None:
        """Positive control: right-padding (this repo's own convention) differs."""
        right = (bytes.fromhex("1a2b3c4d5e6f") + b"\x00" * 8)[:8]
        assert right == bytes.fromhex("1a2b3c4d5e6f0000"), "control: right-pad layout"
        assert normalize_device_secret("1a2b3c4d5e6f") != right

    def test_full_eight_byte_secret_is_unchanged(self) -> None:
        assert normalize_device_secret("0011223344556677") == bytes.fromhex("0011223344556677")

    def test_separators_and_case_are_ignored(self) -> None:
        assert normalize_device_secret(" 1A:2B-3C 4D:5E:6F ") == bytes.fromhex("00001a2b3c4d5e6f")

    def test_result_is_always_eight_bytes(self) -> None:
        for value in ("1a2b3c4d5e6f", "0011223344556677"):
            assert len(normalize_device_secret(value)) == 8

    @pytest.mark.parametrize("bad", ["", "1a2b3c", "1a2b3c4d5e6f7", "zz2b3c4d5e6f", "1a2b3c4d5e6f778899", None])
    def test_rejects_wrong_length_or_non_hex(self, bad: str | None) -> None:
        with pytest.raises(ValueError):
            normalize_device_secret(bad)  # type: ignore[arg-type]

    def test_stored_hex_round_trips_through_the_coordinator(self) -> None:
        """The flow stores secret.hex(); the coordinator does bytes.fromhex(stored)."""
        secret = normalize_device_secret("1a2b3c4d5e6f")
        assert bytes.fromhex(secret.hex()) == secret


class TestNoReplyIsNotAnAnswer:
    """Guard: a missing reply must never be read as a definitive answer.

    Observed on a W4XUVC: the fountain was bound, a CMD 213 timed out, the flow
    took that as "unbound" and wrote CMD 73, and the binding was gone. Each test
    below pairs the old conflating behaviour (positive control) with the new.
    """

    def test_control_parse_device_id_conflates_no_reply_with_unbound(self) -> None:
        """Positive control: the old reader returns the 'unbound' sentinel."""
        assert parse_device_id(b"") == 0
        assert parse_device_id(b"\x00\x01") == 0

    @pytest.mark.parametrize("payload", [None, b"", b"\x00\x01\x02"])
    def test_require_device_id_raises_on_missing_or_short_reply(self, payload: bytes | None) -> None:
        with pytest.raises(DeviceReplyMissing):
            require_device_id(payload)

    def test_require_device_id_still_reports_a_real_zero(self) -> None:
        """A genuine 8-byte zero id is an answer: the device IS unbound."""
        assert require_device_id(bytes(8) + b"20260307W40704") == 0

    def test_require_device_id_reads_a_bound_id(self) -> None:
        payload = bytes.fromhex("0000000017d8d64c") + b"20260307W40704"
        assert require_device_id(payload) == 400086604

    @pytest.mark.parametrize("payload", [None, b""])
    def test_auth_accepted_raises_on_no_reply(self, payload: bytes | None) -> None:
        with pytest.raises(DeviceReplyMissing):
            auth_accepted(payload)

    def test_auth_accepted_reads_accept_and_reject(self) -> None:
        assert auth_accepted(b"\x01") is True
        assert auth_accepted(b"\x00") is False

    def test_missing_reply_is_a_value_error(self) -> None:
        """Callers catching ValueError (or Exception) still see it."""
        assert issubclass(DeviceReplyMissing, ValueError)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, b"", b"\x00\x01\x02"])
async def test_async_check_initialized_rejects_incomplete_device_id(payload: bytes | None) -> None:
    """The async client propagates an unknown binding state and disconnects."""
    client = PetkitBleClient(MagicMock())
    client._connect = AsyncMock()
    client._send_and_wait = AsyncMock(return_value=payload)
    client.disconnect = AsyncMock()

    with pytest.raises(DeviceReplyMissing):
        await client.async_check_initialized()

    client._send_and_wait.assert_awaited_once()
    client.disconnect.assert_awaited_once()
