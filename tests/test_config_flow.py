"""Tests for Petkit BLE config-flow error handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.petkit_ble import config_flow


def test_unreachable_device_returns_retryable_form() -> None:
    """A device-busy state must not create an unusable secretless entry."""
    flow = SimpleNamespace(
        async_show_form=MagicMock(return_value={"type": "form"}),
        async_create_entry=MagicMock(),
    )

    result = config_flow._show_init_error(flow, "Petkit_W4XUVC_test", "cannot_connect")

    assert result == {"type": "form"}
    flow.async_create_entry.assert_not_called()
    flow.async_show_form.assert_called_once_with(
        step_id="init_device",
        description_placeholders={"name": "Petkit_W4XUVC_test"},
        errors={"base": "cannot_connect"},
    )
