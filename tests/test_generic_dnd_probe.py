"""Tests for the read-only generic CMD 216 DND probe."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from custom_components.petkit_ble import ble_client
from custom_components.petkit_ble.ble_client import PetkitBleClient, PetkitFountainData
from custom_components.petkit_ble.button import (
    async_setup_entry as async_setup_button,
)
from custom_components.petkit_ble.const import (
    ALIAS_CTW3,
    ALIAS_W4X,
    CMD_AUTH_VERIFY,
    CMD_GET_DEVICE_INFO,
    CMD_GET_EXT_DND,
    FRAME_TYPE_SEND,
)
from custom_components.petkit_ble.coordinator import PetkitBleCoordinator


@pytest.mark.asyncio
async def test_client_probe_sends_only_cmd_216_and_disconnects() -> None:
    client = PetkitBleClient(MagicMock())
    client._connect = AsyncMock()
    client._send_and_wait = AsyncMock(
        side_effect=[
            bytes(8),
            b"\x01",
            bytes.fromhex("01010000000002fa02ff00"),
        ]
    )
    client.disconnect = AsyncMock()

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(ble_client.asyncio, "sleep", AsyncMock())
        payload = await client.async_probe_extended_dnd(ALIAS_W4X, bytes(8))

    assert payload == bytes.fromhex("01010000000002fa02ff00")
    calls = client._send_and_wait.await_args_list
    assert [call.args[0] for call in calls] == [
        CMD_GET_DEVICE_INFO,
        CMD_AUTH_VERIFY,
        CMD_GET_EXT_DND,
    ]
    assert calls[-1] == call(
        CMD_GET_EXT_DND,
        FRAME_TYPE_SEND,
        [],
        timeout=2.0,
        quiet=True,
    )
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_client_probe_disconnects_when_authentication_fails() -> None:
    client = PetkitBleClient(MagicMock())
    client._connect = AsyncMock()
    client._authenticate = AsyncMock(side_effect=RuntimeError("rejected"))
    client._send_and_wait = AsyncMock()
    client.disconnect = AsyncMock()

    with pytest.raises(RuntimeError, match="rejected"):
        await client.async_probe_extended_dnd(ALIAS_W4X, bytes(8))

    client._send_and_wait.assert_not_awaited()
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_coordinator_probe_parses_response_without_mutating_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    data = PetkitFountainData(alias=ALIAS_W4X)
    original = data.__dict__.copy()
    probe_client = MagicMock()
    probe_client.async_probe_extended_dnd = AsyncMock(return_value=bytes.fromhex("01010000000002fa02ff00"))
    coordinator = MagicMock()
    coordinator.data = data
    coordinator._ble_lock = asyncio.Lock()
    coordinator._name = "fountain"
    coordinator._address = "AA:BB:CC:DD:EE:FF"
    coordinator._alias = ALIAS_W4X
    coordinator._secret = bytes(8)
    coordinator._get_ble_client = AsyncMock(return_value=probe_client)

    await PetkitBleCoordinator.async_probe_extended_dnd(coordinator)

    probe_client.async_probe_extended_dnd.assert_awaited_once_with(ALIAS_W4X, bytes(8))
    assert data.__dict__ == original
    assert "slots=((762, 767),)" in caplog.text
    assert coordinator._ble_lock.locked() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [ALIAS_CTW3, ""])
async def test_coordinator_probe_is_not_available_for_ctw3_or_missing_data(
    alias: str,
) -> None:
    coordinator = MagicMock()
    coordinator.data = PetkitFountainData(alias=alias) if alias else None
    coordinator._ble_lock = asyncio.Lock()
    coordinator._get_ble_client = AsyncMock()

    await PetkitBleCoordinator.async_probe_extended_dnd(coordinator)

    coordinator._get_ble_client.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alias", "probe_expected"),
    [(ALIAS_CTW3, False), (ALIAS_W4X, True)],
)
async def test_probe_button_is_non_ctw3_only(alias: str, probe_expected: bool) -> None:
    coordinator = MagicMock()
    coordinator.data = PetkitFountainData(alias=alias)
    coordinator.config_entry = MagicMock()
    coordinator.hass = MagicMock()
    config_entry = MagicMock()
    config_entry.runtime_data = coordinator
    config_entry.data = {
        "address": "AA:BB:CC:DD:EE:FF",
        "model": alias,
        "name": "Petkit",
    }
    coordinator.config_entry = config_entry
    added_buttons = []

    await async_setup_button(MagicMock(), config_entry, added_buttons.extend)

    keys = {button.entity_description.key for button in added_buttons}
    assert ("probe_extended_dnd" in keys) is probe_expected
    assert ("initialize_ctw3_settings" in keys) is (not probe_expected)
