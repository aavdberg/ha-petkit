"""Authentication payloads must stay out of diagnostics."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import PetkitBleClient
from custom_components.petkit_ble.const import CMD_AUTH_VERIFY, CMD_DEVICE_INIT, CMD_GET_STATE, FRAME_TYPE_SEND

SECRET = bytes.fromhex("0123456789abcdef")


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [CMD_DEVICE_INIT, CMD_AUTH_VERIFY])
async def test_authentication_frames_do_not_log_payload(command: int, caplog: pytest.LogCaptureFixture) -> None:
    """Neither outgoing nor incoming credential bytes may reach debug logs."""
    client = PetkitBleClient(MagicMock())
    client._client = MagicMock(write_gatt_char=AsyncMock())
    client._rx_queue.put_nowait(bytes([0xFA, 0xFC, 0xFD, command, 2, 0, 8, 0]) + SECRET + b"\xfb")

    with caplog.at_level(logging.DEBUG, logger="custom_components.petkit_ble.ble_client"):
        response = await client._send_and_wait(command, FRAME_TYPE_SEND, list(SECRET))

    assert response == SECRET
    assert SECRET.hex() not in caplog.text
    assert f"CMD {command}" in caplog.text


@pytest.mark.asyncio
async def test_unparseable_notification_does_not_log_payload(caplog: pytest.LogCaptureFixture) -> None:
    """A malformed credential notification can arrive while reading telemetry."""
    client = PetkitBleClient(MagicMock())
    client._client = MagicMock(write_gatt_char=AsyncMock())
    client._rx_queue.put_nowait(b"\xff" + SECRET)
    client._rx_queue.put_nowait(bytes.fromhex("fafcfdd2020002000102fb"))

    with caplog.at_level(logging.DEBUG, logger="custom_components.petkit_ble.ble_client"):
        response = await client._send_and_wait(CMD_GET_STATE, FRAME_TYPE_SEND, [])

    assert response == b"\x01\x02"
    assert SECRET.hex() not in caplog.text


@pytest.mark.asyncio
async def test_telemetry_remains_available_in_debug_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Noncredential frames still help diagnose device protocol failures."""
    client = PetkitBleClient(MagicMock())
    client._client = MagicMock(write_gatt_char=AsyncMock())
    client._rx_queue.put_nowait(bytes.fromhex("fafcfdd2020002000102fb"))

    with caplog.at_level(logging.DEBUG, logger="custom_components.petkit_ble.ble_client"):
        response = await client._send_and_wait(CMD_GET_STATE, FRAME_TYPE_SEND, [])

    assert response == b"\x01\x02"
    assert "fafcfdd2020002000102fb" in caplog.text


@pytest.mark.asyncio
async def test_failed_authentication_does_not_include_response_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed reply must not leak a credential through a polling error."""
    monkeypatch.setattr("custom_components.petkit_ble.ble_client.AUTH_STEP_DELAY", 0)
    client = PetkitBleClient(MagicMock())
    client._send_and_wait = AsyncMock(side_effect=[bytes(8), b"\x00" + SECRET])

    with pytest.raises(RuntimeError, match="Authentication failed") as error:
        await client._authenticate("CTW3", SECRET)

    assert SECRET.hex() not in str(error.value)
