"""Tests for the charging history action."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zeeda.api import Session, ZeedaApi, ZeedaAuthError
from custom_components.zeeda.const import DOMAIN
from custom_components.zeeda.coordinator import ZeedaCoordinator


def _order(n: int) -> dict:
    return {
        "chargePointOrderNo": f"o{n}",
        "showBeginTimeStamp": "2026-11-13 16:31:50",
        "showEndTimeStamp": "2026-11-13 19:40:00",
        "chargeDuration": 11290,
        "chargingEnergyValue": 14.854,
        "chargePoint": {"chargePointCode": "Z1"},
        "user": {"account": "private@example.com"},
    }


async def test_orders_follow_pages_and_drop_duplicates() -> None:
    api = ZeedaApi(Mock())
    api._post = AsyncMock(
        side_effect=[
            [_order(n) for n in range(10)],
            [_order(n) for n in range(10)],  # server treating page 0 and 1 alike
            [_order(10)],
        ]
    )
    assert len(await api.get_charge_orders(7, "2026-11")) == 11
    assert [c.kwargs["page"]["pageIndex"] for c in api._post.await_args_list] == [0, 1, 2]
    assert api._post.await_args.args[1] == {"uid": 7, "checkTime": "2026-11-01"}


@pytest.fixture
async def entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "u", "password": "p"})
    entry.add_to_hass(hass)
    coordinator = ZeedaCoordinator(hass, entry)
    coordinator._session = Session("https://x/", "t", 7, 1, 0)
    coordinator._api = Mock()
    coordinator._api.get_monthly_data = AsyncMock(
        return_value={"chargeAmount": 14.854, "chargeCount": 1, "chargeDuration": 3.1}
    )
    coordinator._api.get_charge_orders = AsyncMock(return_value=[_order(1)])
    entry.runtime_data = coordinator
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = coordinator
    yield entry
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def _call(hass, entry_id: str, month: str = "2026-11"):
    return await hass.services.async_call(
        DOMAIN,
        "get_charge_history",
        {"config_entry_id": entry_id, "month": month},
        blocking=True,
        return_response=True,
    )


async def test_action_returns_sessions_without_personal_data(hass, entry) -> None:
    result = await _call(hass, entry.entry_id)
    assert result["total_energy_kwh"] == 14.854
    assert result["sessions"][0]["energy_kwh"] == 14.854
    assert result["sessions"][0]["duration_s"] == 11290
    assert "private@example.com" not in str(result)


async def test_expired_token_logs_in_once(hass, entry) -> None:
    coordinator = entry.runtime_data
    coordinator._api.get_monthly_data.side_effect = [ZeedaAuthError("x"), {}]
    coordinator._attempt_login = AsyncMock()
    assert (await _call(hass, entry.entry_id))["count"] is None
    coordinator._attempt_login.assert_awaited_once()


async def test_errors(hass, entry) -> None:
    with pytest.raises(ServiceValidationError):
        await _call(hass, "missing")
    with pytest.raises(vol.Invalid):
        await _call(hass, entry.entry_id, "2026-13")
    entry.runtime_data._api.get_monthly_data.side_effect = TimeoutError()
    with pytest.raises(HomeAssistantError):
        await _call(hass, entry.entry_id)
