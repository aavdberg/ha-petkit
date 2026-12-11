"""Tests for Petkit BLE config-flow error handling."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble import config_flow
from custom_components.petkit_ble.const import CONF_ADDRESS, CONF_MODEL, CONF_NAME
from custom_components.petkit_ble.protocol import AuthenticationRejected, DeviceReplyMissing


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
