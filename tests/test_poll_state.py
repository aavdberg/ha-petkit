"""A CTW3 poll requires complete state even when optional reads time out."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import PetkitBleClient, PetkitFountainData
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    ALIAS_W5,
    CMD_AUTH_VERIFY,
    CMD_GET_BATTERY,
    CMD_GET_CONFIG,
    CMD_GET_DEVICE_INFO,
    CMD_GET_EXT_DND,
    CMD_GET_EXT_LIGHT,
    CMD_GET_FIRMWARE,
    CMD_GET_STATE,
    CMD_SET_TIME,
    CMD_WRITE_DND_SCHEDULE,
    CMD_WRITE_LIGHT_SCHEDULE,
)
from custom_components.petkit_ble.protocol import AuthenticationRejected


@pytest.fixture
def poll_client(monkeypatch: pytest.MonkeyPatch) -> PetkitBleClient:
    """Keep authentication and polling real; replace only Bluetooth transport."""
    monkeypatch.setattr("custom_components.petkit_ble.ble_client.AUTH_STEP_DELAY", 0)
    client = PetkitBleClient(MagicMock())
    client._client = MagicMock(read_gatt_char=AsyncMock(return_value=b""))
    client._connect = AsyncMock()
    client.disconnect = AsyncMock()
    return client


def set_state_response(client: PetkitBleClient, payload: bytes | None) -> None:
    """Identity/authentication succeed; all optional queries time out."""
    replies = {CMD_GET_DEVICE_INFO: bytes(8), CMD_AUTH_VERIFY: b"\x01", CMD_GET_STATE: payload}
    client._send_and_wait = AsyncMock(side_effect=lambda cmd, *args, **kwargs: replies.get(cmd))


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, b"", bytes(25)], ids=["missing", "empty", "truncated"])
async def test_ctw3_poll_rejects_incomplete_state(poll_client: PetkitBleClient, payload: bytes | None) -> None:
    """An unread state must raise instead of returning available zero readings."""
    set_state_response(poll_client, payload)

    with pytest.raises(RuntimeError, match="CMD 210"):
        await poll_client.async_poll(ALIAS_CTW3)

    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alias", "fixture_name", "expected_filter"),
    [
        (ALIAS_CTW3, "sample_ctw3_state_payload", 80),
        (ALIAS_W5, "sample_generic_state_payload", 60),
        ("Unknown", "sample_ctw3_state_payload", 80),
    ],
)
async def test_complete_state_succeeds_when_optional_reads_time_out(
    poll_client: PetkitBleClient, request: pytest.FixtureRequest, alias: str, fixture_name: str, expected_filter: int
) -> None:
    """The 26-byte CTW3 boundary and shorter generic format remain valid."""
    payload = request.getfixturevalue(fixture_name)
    set_state_response(poll_client, payload)

    data = await poll_client.async_poll(alias)

    assert data.alias == (ALIAS_CTW3 if alias == "Unknown" else alias)
    assert data.raw_state == payload
    assert data.power_status == 1
    assert data.filter_percent == expected_filter
    assert data.config_loaded is False
    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_state_only_poll_preserves_full_poll_metadata(
    poll_client: PetkitBleClient, sample_generic_state_payload: bytes
) -> None:
    """A lightweight poll reads CMD 210 without discarding full-poll fields."""
    set_state_response(poll_client, sample_generic_state_payload)
    previous = PetkitFountainData(
        alias=ALIAS_W5,
        firmware="63",
        hardware_version="2",
        battery_voltage_mv_66=3300,
        smart_time_on=5,
        smart_time_off=10,
        config_loaded=True,
    )

    data = await poll_client.async_poll_state(ALIAS_W5, bytes(8), previous)

    commands = [call.args[0] for call in poll_client._send_and_wait.await_args_list]
    assert commands == [CMD_GET_DEVICE_INFO, CMD_AUTH_VERIFY, CMD_SET_TIME, CMD_GET_STATE]
    assert CMD_GET_FIRMWARE not in commands
    assert CMD_GET_CONFIG not in commands
    assert CMD_GET_BATTERY not in commands
    assert data is not previous
    assert data.firmware == previous.firmware
    assert data.hardware_version == previous.hardware_version
    assert data.battery_voltage_mv_66 == previous.battery_voltage_mv_66
    assert data.config_loaded is True
    assert data.raw_state == sample_generic_state_payload
    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, b"", bytes(11)], ids=["missing", "empty", "truncated"])
async def test_generic_poll_rejects_incomplete_state(poll_client: PetkitBleClient, payload: bytes | None) -> None:
    """A failed generic state read must not publish stale or default readings."""
    set_state_response(poll_client, payload)

    with pytest.raises(RuntimeError, match="CMD 210"):
        await poll_client.async_poll(ALIAS_W5)

    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_state_only_poll_rejects_missing_generic_state(poll_client: PetkitBleClient) -> None:
    """A lightweight poll must not publish the previous state as a new success."""
    set_state_response(poll_client, None)

    with pytest.raises(RuntimeError, match="CMD 210"):
        await poll_client.async_poll_state(ALIAS_W5, bytes(8), PetkitFountainData(alias=ALIAS_W5))

    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_ctw3_full_poll_probes_extended_schedules(
    poll_client: PetkitBleClient, sample_ctw3_state_payload: bytes
) -> None:
    """A CTW3 full poll reads schedules without sending write commands."""
    light_payload = bytes.fromhex("010100000000003c02a800")
    dnd_payload = bytes.fromhex("010100000000054001a400")
    replies = {
        CMD_GET_DEVICE_INFO: bytes(8),
        CMD_AUTH_VERIFY: b"\x01",
        CMD_GET_STATE: sample_ctw3_state_payload,
        CMD_GET_EXT_LIGHT: light_payload,
        CMD_GET_EXT_DND: dnd_payload,
    }
    poll_client._send_and_wait = AsyncMock(side_effect=lambda cmd, *args, **kwargs: replies.get(cmd))

    data = await poll_client.async_poll(ALIAS_CTW3)

    commands = [call.args[0] for call in poll_client._send_and_wait.await_args_list]
    assert CMD_GET_EXT_LIGHT in commands
    assert CMD_GET_EXT_DND in commands
    assert CMD_WRITE_LIGHT_SCHEDULE not in commands
    assert CMD_WRITE_DND_SCHEDULE not in commands
    assert data.led_schedule == ((60, 680),)
    assert data.dnd_schedule == ((1344, 420),)
    assert data.led_schedule_raw == light_payload
    assert data.dnd_schedule_raw == dnd_payload
    poll_client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_generic_poll_does_not_probe_extended_schedules(
    poll_client: PetkitBleClient, sample_generic_state_payload: bytes
) -> None:
    """Generic devices keep their existing CMD 211-based schedule path."""
    set_state_response(poll_client, sample_generic_state_payload)

    await poll_client.async_poll(ALIAS_W5)

    commands = [call.args[0] for call in poll_client._send_and_wait.await_args_list]
    assert CMD_GET_EXT_LIGHT not in commands
    assert CMD_GET_EXT_DND not in commands


@pytest.mark.asyncio
async def test_verify_existing_secret_requires_complete_state_read() -> None:
    """CMD 86 success alone must not validate an unusable stored secret."""
    client = PetkitBleClient(MagicMock())
    client._connect = AsyncMock()
    client._authenticate = AsyncMock()
    client._async_read_state = AsyncMock(side_effect=RuntimeError("CMD 210 missing"))
    client.disconnect = AsyncMock()

    with pytest.raises(RuntimeError, match="CMD 210"):
        await client.async_verify_secret(bytes.fromhex("0123456789abcdef"), ALIAS_CTW3)

    client._authenticate.assert_awaited_once_with(ALIAS_CTW3, bytes.fromhex("0123456789abcdef"))
    client._async_read_state.assert_awaited_once()
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_verify_existing_secret_preserves_explicit_rejection() -> None:
    """A definite CMD 86 rejection remains distinguishable from link failure."""
    client = PetkitBleClient(MagicMock())
    client._client = MagicMock(write_gatt_char=AsyncMock())
    client._connect = AsyncMock()
    client.disconnect = AsyncMock()
    client._send_and_wait = AsyncMock(side_effect=[bytes(8), b"\x00"])
    client._async_read_state = AsyncMock()

    with pytest.raises(AuthenticationRejected):
        await client.async_verify_secret(bytes.fromhex("0123456789abcdef"), ALIAS_CTW3)

    client._async_read_state.assert_not_awaited()
