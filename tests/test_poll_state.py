"""A CTW3 poll requires complete state even when optional reads time out."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.petkit_ble.ble_client import PetkitBleClient
from custom_components.petkit_ble.const import ALIAS_CTW3, ALIAS_W5, CMD_AUTH_VERIFY, CMD_GET_DEVICE_INFO, CMD_GET_STATE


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
