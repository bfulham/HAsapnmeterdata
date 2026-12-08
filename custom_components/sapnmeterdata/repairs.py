"""Repairs for SA Power Networks Meter Data."""

from __future__ import annotations

from typing import cast

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .config_flow import _error_key
from .const import DOMAIN, PORTAL_LOGIN_URL
from .coordinator import SAPNConfigEntry, portal_session
from .portal import SAPNClient, SAPNError


class PasswordChangeRepairFlow(RepairsFlow):
    """Save the new password the user chose on the SAPN website."""

    def __init__(self, entry: SAPNConfigEntry) -> None:
        """Initialize the flow."""
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Start the fix flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Check the new password with SAPN and save it."""
        errors: dict[str, str] = {}
        email = self._entry.data[CONF_EMAIL]
        if user_input is not None:
            try:
                with portal_session(self.hass) as session:
                    await SAPNClient(session, email, user_input[CONF_PASSWORD]).login()
            except SAPNError as err:
                errors["base"] = _error_key(err)
            else:
                # Changing the entry's data reloads it, which syncs again.
                self.hass.config_entries.async_update_entry(
                    self._entry,
                    data={**self._entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                )
                return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"email": email, "url": PORTAL_LOGIN_URL},
            errors=errors,
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the flow that fixes a repair issue."""
    assert data is not None
    entry = hass.config_entries.async_get_entry(cast(str, data["entry_id"]))
    assert entry is not None and entry.domain == DOMAIN
    return PasswordChangeRepairFlow(entry)
