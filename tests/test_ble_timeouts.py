"""A stalled BLE backend must not keep a poll or its cleanup alive indefinitely."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble import ble_client
from custom_components.petkit_ble.ble_client import PetkitBleClient
from custom_components.petkit_ble.const import ALIAS_CTW3


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Use a short transport deadline without changing the protocol response timeout."""
    monkeypatch.setattr(ble_client, "_GATT_TIMEOUT", 0.01)
    return AsyncMock()


async def stall(*args, **kwargs) -> None:
    """Simulate a backend waiting for a D-Bus reply."""
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_poll_bounds_write_and_cleanup(transport: AsyncMock) -> None:
    """Even if all three operations hang, preserve the original write failure."""
    client = PetkitBleClient(MagicMock())
    client._client = transport
    client._connect = AsyncMock()
    transport.write_gatt_char.side_effect = stall
    transport.stop_notify.side_effect = stall
    transport.disconnect.side_effect = stall

    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError, match="writing CMD 213"):
            await client.async_poll(ALIAS_CTW3)
        await client.disconnect()

    transport.write_gatt_char.assert_awaited_once()
    transport.stop_notify.assert_awaited_once()
    transport.disconnect.assert_awaited_once()
    assert client._client is None


@pytest.mark.asyncio
async def test_cancel_during_unsubscribe_still_disconnects(transport: AsyncMock) -> None:
    """External cancellation must reach the caller."""
    client = PetkitBleClient(MagicMock())
    client._client = transport
    transport.stop_notify.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await client.disconnect()

    transport.disconnect.assert_awaited_once()
    assert client._client is None


@pytest.mark.asyncio
async def test_stalled_cache_cleanup_allows_reconnect(transport: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale GATT cache must not block the existing reconnect attempt."""
    client = PetkitBleClient(MagicMock())
    client._client = transport
    transport.clear_cache.side_effect = stall
    transport.disconnect.side_effect = stall
    replacement = AsyncMock()
    monkeypatch.setattr(ble_client, "establish_connection", AsyncMock(return_value=replacement))

    async with asyncio.timeout(1):
        await client._clear_cache_and_reconnect()

    transport.disconnect.assert_awaited_once()
    assert client._client is replacement


@pytest.mark.asyncio
async def test_stalled_subscription_times_out(transport: AsyncMock) -> None:
    """Bound notification setup before the first write."""
    client = PetkitBleClient(MagicMock())
    client._client = transport
    transport.start_notify.side_effect = stall

    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await client._start_notify_with_cache_retry()
