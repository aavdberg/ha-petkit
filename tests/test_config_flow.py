"""Tests for Petkit BLE config-flow error handling."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble import config_flow
from custom_components.petkit_ble.const import CONF_ADDRESS, CONF_MODEL, CONF_NAME
from custom_components.petkit_ble.protocol import AuthenticationRejected, DeviceReplyMissing


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("A4:C1:38:AB:CD:EF", "A4:C1:38:AB:CD:EF"),
        ("a4:c1:38:ab:cd:ef", "A4:C1:38:AB:CD:EF"),
        ("A4C138ABCDEF", "A4:C1:38:AB:CD:EF"),
        ("A4-C1-38-AB-CD-EF", "A4:C1:38:AB:CD:EF"),
        (" A4 C1 38 AB CD EF ", "A4:C1:38:AB:CD:EF"),
    ],
)
def test_normalize_bluetooth_address(address: str, expected: str) -> None:
    """Common MAC address formats normalize to Home Assistant's canonical form."""
    assert config_flow.normalize_bluetooth_address(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "",
        "A4:C1:38:AB:CD",
        "A4:C1:38:AB:CD:EF:01",
        "A4:C1:38:AB:CD:EG",
        "not-a-mac-address",
    ],
)
def test_normalize_bluetooth_address_rejects_invalid_input(address: str) -> None:
    """Malformed MAC addresses fail before any Bluetooth lookup."""
    with pytest.raises(ValueError):
        config_flow.normalize_bluetooth_address(address)


def _flow() -> config_flow.PetkitBleConfigFlow:
    """Build a real flow object with observable result methods."""
    flow = config_flow.PetkitBleConfigFlow()
    flow.hass = MagicMock()
    flow._pending_data = {
        CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
        CONF_NAME: "Petkit_W4XUVC_test",
        CONF_MODEL: "W4XUVC",
    }
    flow.async_show_form = MagicMock(return_value={"type": "form"})
    flow.async_create_entry = MagicMock()
    return flow


@pytest.mark.asyncio
async def test_manual_compact_address_is_normalized_before_init() -> None:
    """A compact manual address is canonicalized before lookup and persistence."""
    flow = _flow()
    flow._discovered_devices = {}
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()
    flow.async_step_init_device = AsyncMock(return_value={"type": "form"})

    result = await flow.async_step_user({CONF_ADDRESS: "a4c138abcdef", CONF_NAME: "Petkit_CTW2_test"})

    assert result == {"type": "form"}
    flow.async_set_unique_id.assert_awaited_once_with("A4:C1:38:AB:CD:EF")
    assert flow._pending_data == {
        CONF_ADDRESS: "A4:C1:38:AB:CD:EF",
        CONF_NAME: "Petkit_CTW2_test",
        CONF_MODEL: "CTW2",
    }
    flow.async_step_init_device.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_invalid_manual_address_returns_address_error() -> None:
    """Malformed manual input never starts initialization."""
    flow = _flow()
    flow.async_set_unique_id = AsyncMock()
    flow.async_step_init_device = AsyncMock()

    result = await flow.async_step_user({CONF_ADDRESS: "not-a-mac"})

    assert result == {"type": "form"}
    flow.async_set_unique_id.assert_not_awaited()
    flow.async_step_init_device.assert_not_awaited()
    assert flow.async_show_form.call_args.kwargs["errors"] == {"base": "invalid_address"}


@pytest.mark.asyncio
async def test_unreachable_device_returns_retryable_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device-busy state must not create an unusable secretless entry."""
    flow = _flow()
    flow._async_init_with_secret = AsyncMock()
    monkeypatch.setattr(config_flow, "async_ble_device_from_address", MagicMock(return_value=None))

    result = await flow.async_step_init_device()

    assert result == {"type": "form"}
    flow.async_create_entry.assert_not_called()
    flow._async_init_with_secret.assert_not_awaited()
    flow.async_show_form.assert_called_once_with(
        step_id="init_device",
        description_placeholders={"name": "Petkit_W4XUVC_test"},
        errors={"base": "cannot_connect"},
    )


@pytest.mark.asyncio
async def test_missing_binding_reply_returns_retryable_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CMD 213 reply must not initialize or create an entry."""
    flow = _flow()
    flow._async_init_with_secret = AsyncMock()
    client = MagicMock()
    client.async_check_initialized = AsyncMock(side_effect=DeviceReplyMissing("timeout"))
    monkeypatch.setattr(config_flow, "async_ble_device_from_address", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(config_flow, "PetkitBleClient", MagicMock(return_value=client))

    result = await flow.async_step_init_device()

    assert result == {"type": "form"}
    client.async_check_initialized.assert_awaited_once()
    flow.async_create_entry.assert_not_called()
    flow._async_init_with_secret.assert_not_awaited()
    flow.async_show_form.assert_called_once_with(
        step_id="init_device",
        description_placeholders={"name": "Petkit_W4XUVC_test"},
        errors={"base": "cannot_connect"},
    )


@pytest.mark.asyncio
async def test_explicit_secret_rejection_reports_invalid_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CMD 86 rejection is different from a connection failure."""
    flow = _flow()
    client = MagicMock()
    client.async_verify_secret = AsyncMock(side_effect=AuthenticationRejected("rejected"))
    monkeypatch.setattr(config_flow, "async_ble_device_from_address", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(config_flow, "PetkitBleClient", MagicMock(return_value=client))

    result = await flow.async_step_enter_secret({"device_secret": bytes(6).hex()})

    assert result == {"type": "form"}
    flow.async_create_entry.assert_not_called()
    assert flow.async_show_form.call_args.kwargs["errors"] == {"base": "invalid_secret"}
