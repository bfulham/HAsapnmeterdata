"""Tests for the repair that saves a new SAPN password."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.sapnmeterdata.const import DOMAIN, ISSUE_PASSWORD_CHANGE
from custom_components.sapnmeterdata.portal import (
    SAPNAuthError,
    SAPNPasswordChangeRequiredError,
)
from custom_components.sapnmeterdata.repairs import async_create_fix_flow

from .common import FIRST, LATEST, NMI, PASSWORD, FakePortal, async_setup

pytestmark = pytest.mark.usefixtures("integration", "frozen_time")

NEW_PASSWORD = "a new password"


async def start_flow(hass: HomeAssistant, portal: FakePortal):
    """Raise the issue and create its fix flow."""
    portal.add(NMI, "E1", FIRST, LATEST)
    entry = await async_setup(hass)
    portal.login_errors = [SAPNPasswordChangeRequiredError("Set a new password")]
    await entry.runtime_data.async_refresh()
    issue_id = f"{ISSUE_PASSWORD_CHANGE}_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "test"
    return entry, issue_id, flow


async def test_new_password_is_saved(hass: HomeAssistant, portal: FakePortal) -> None:
    """The new password is checked with SAPN, saved, and the issue goes away."""
    entry, issue_id, flow = await start_flow(hass, portal)

    result = await flow.async_step_init()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"

    with patch("custom_components.sapnmeterdata.repairs.SAPNClient", portal.client):
        result = await flow.async_step_confirm({CONF_PASSWORD: NEW_PASSWORD})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    assert entry.data[CONF_PASSWORD] == NEW_PASSWORD
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (SAPNAuthError("Your login attempt has failed."), "invalid_auth"),
        (SAPNPasswordChangeRequiredError("still"), "password_change_required"),
    ],
)
async def test_rejected_password_is_not_saved(
    hass: HomeAssistant, portal: FakePortal, error: Exception, key: str
) -> None:
    """A password SAPN does not accept is reported and left unsaved."""
    entry, issue_id, flow = await start_flow(hass, portal)
    portal.login_errors = [error]

    with patch("custom_components.sapnmeterdata.repairs.SAPNClient", portal.client):
        result = await flow.async_step_confirm({CONF_PASSWORD: NEW_PASSWORD})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": key}
    assert entry.data[CONF_PASSWORD] == PASSWORD
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
