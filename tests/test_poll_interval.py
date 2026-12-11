"""Tests for power-aware polling intervals."""

from __future__ import annotations

from custom_components.petkit_ble.ble_client import PetkitFountainData
from custom_components.petkit_ble.const import (
    AC_POLL_INTERVAL,
    ALIAS_CTW3,
    ALIAS_W5,
    FULL_POLL_INTERVAL,
    POLL_INTERVAL,
)
from custom_components.petkit_ble.coordinator import _full_poll_due, _poll_interval_for


def test_ac_only_model_uses_fast_polling() -> None:
    """AC-only models poll more frequently."""
    assert _poll_interval_for(PetkitFountainData(alias=ALIAS_W5)) == AC_POLL_INTERVAL


def test_ctw3_uses_fast_polling_while_charging() -> None:
    """A battery-capable model on mains power polls while charging."""
    data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=1)
    assert _poll_interval_for(data) == AC_POLL_INTERVAL


def test_ctw3_uses_fast_polling_when_fully_charged() -> None:
    """A full battery connected to mains also uses fast polling."""
    data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=2)
    assert _poll_interval_for(data) == AC_POLL_INTERVAL


def test_ctw3_uses_normal_polling_on_battery() -> None:
    """Battery operation retains the existing conservative interval."""
    data = PetkitFountainData(alias=ALIAS_CTW3, electric_status=0)
    assert _poll_interval_for(data) == POLL_INTERVAL


def test_full_poll_is_required_initially_and_after_one_minute() -> None:
    """Full metadata is refreshed on startup and at the one-minute boundary."""
    assert _full_poll_due(None, 1_000.0)
    assert not _full_poll_due(1_000.0, 1_000.0 + FULL_POLL_INTERVAL - 0.1)
    assert _full_poll_due(1_000.0, 1_000.0 + FULL_POLL_INTERVAL)
