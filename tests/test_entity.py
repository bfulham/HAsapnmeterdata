"""Tests for how the meter device is linked to the account device."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.sapnmeterdata.const import DOMAIN
from custom_components.sapnmeterdata.entity import SAPNMeterEntity

from .common import FIRST, LATEST, NMI, FakePortal, async_setup

pytestmark = pytest.mark.usefixtures("integration", "frozen_time")


async def test_meter_device_is_linked_to_account_device(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """The meter device is registered under the account device."""
    portal.add(NMI, "E1", FIRST, LATEST)
    entry = await async_setup(hass)

    registry = dr.async_get(hass)
    account = registry.async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    meter = registry.async_get_device(identifiers={(DOMAIN, NMI)})
    assert account is not None
    assert meter is not None
    assert meter.via_device_id == account.id


async def test_via_device_id_is_used_when_the_parent_is_registered(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """The device info carries the parent's registry ID, not its identifiers."""
    portal.add(NMI, "E1", FIRST, LATEST)
    entry = await async_setup(hass)
    entity = SAPNMeterEntity(entry.runtime_data, NMI, "latest_data")

    with patch.object(
        dr, "async_get_device_id_by_identifier", create=True, return_value="parent-id"
    ) as lookup:
        info = entity.device_info

    lookup.assert_called_once_with(
        hass, (DOMAIN, entry.entry_id), config_entry_id=entry.entry_id
    )
    assert info["via_device_id"] == "parent-id"
    assert "via_device" not in info


async def test_no_link_while_the_parent_is_not_registered(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """An unregistered parent is skipped rather than failing the entity."""
    portal.add(NMI, "E1", FIRST, LATEST)
    entry = await async_setup(hass)
    entity = SAPNMeterEntity(entry.runtime_data, NMI, "latest_data")

    with patch.object(
        dr, "async_get_device_id_by_identifier", create=True, side_effect=ValueError
    ):
        info = entity.device_info

    assert "via_device_id" not in info
    assert "via_device" not in info
