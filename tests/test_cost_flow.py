"""Tests for editing a meter's cost schedule in the options flow."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sapnmeterdata.const import (
    CONF_COST_SCHEDULES,
    CONF_NMIS,
    DOMAIN,
)

from .common import EMAIL, NMI, NMI_2, OPTIONS, PASSWORD, FakePortal, interval_meter

pytestmark = pytest.mark.usefixtures("integration", "frozen_time")

PEAK = {
    "name": "Peak",
    "channel": "E1",
    "price": 55.0,
    "start": "16:00:00",
    "end": "21:00:00",
    "days": "weekdays",
}


def make_entry(hass: HomeAssistant, options: dict[str, Any] | None = None):
    """Add a config entry without setting it up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=5,
        unique_id=EMAIL,
        data={CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD},
        options=options or OPTIONS,
    )
    entry.add_to_hass(hass)
    return entry


async def go(hass: HomeAssistant, result: dict[str, Any], step: str) -> dict[str, Any]:
    """Choose a menu entry."""
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def open_cost_menu(hass: HomeAssistant, entry: MockConfigEntry):
    """Open the cost schedule menu of a single-meter entry."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await go(hass, result, "cost")
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "cost_menu"
    return result


async def test_build_a_schedule(hass: HomeAssistant) -> None:
    """Rates and a supply charge are saved with the entry's options."""
    entry = make_entry(hass)
    result = await open_cost_menu(hass, entry)
    assert result["description_placeholders"]["rates"] == "No rates yet."
    assert "remove_rate" not in result["menu_options"]

    result = await go(hass, result, "add_rate")
    assert result["step_id"] == "add_rate"
    result = await hass.config_entries.options.async_configure(result["flow_id"], PEAK)
    assert result["step_id"] == "cost_menu"
    assert (
        "Peak (General): 55 c/kWh, 16:00-21:00, weekdays"
        in (result["description_placeholders"]["rates"])
    )

    result = await go(hass, result, "add_rate")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Feed-in",
            "channel": "B1",
            "price": 8.0,
            "start": "00:00:00",
            "end": "00:00:00",
            "days": "all",
            "limit": 5.0,
            "price_above": 2.0,
        },
    )
    assert (
        "Feed-in (Solar): 8 c/kWh up to 5 kWh a day, then 2 c/kWh"
        in (result["description_placeholders"]["rates"])
    )

    result = await go(hass, result, "supply_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supply_charge": 1.2}
    )
    result = await go(hass, result, "cost_save")
    assert result["type"] is FlowResultType.CREATE_ENTRY

    schedule = entry.options[CONF_COST_SCHEDULES][NMI]
    assert schedule["supply_charge"] == 1.2
    assert [rate["name"] for rate in schedule["rates"]] == ["Peak", "Feed-in"]
    assert schedule["rates"][1]["limit"] == 5.0
    assert entry.options[CONF_NMIS] == [NMI]


async def test_limit_needs_a_price_above(hass: HomeAssistant) -> None:
    """A daily limit without a price above it is rejected."""
    entry = make_entry(hass)
    result = await go(hass, await open_cost_menu(hass, entry), "add_rate")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**PEAK, "limit": 5.0}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "limit_needs_price"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**PEAK, "limit": 5.0, "price_above": 70.0}
    )
    assert result["step_id"] == "cost_menu"


async def test_edit_a_rate(hass: HomeAssistant) -> None:
    """A rate is changed in place, keeping its position and other rates."""
    other = {**PEAK, "name": "Off-peak", "price": 22.0, "days": "all"}
    entry = make_entry(
        hass,
        {**OPTIONS, CONF_COST_SCHEDULES: {NMI: {"rates": [{**PEAK}, other]}}},
    )
    result = await go(hass, await open_cost_menu(hass, entry), "edit_rate")
    assert result["step_id"] == "edit_rate"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"rate": "0"}
    )
    assert result["step_id"] == "edit_rate_details"
    defaults = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }
    assert defaults["name"] == "Peak"
    assert defaults["price"] == 55.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**PEAK, "price": 60.0, "limit": 4.0, "price_above": 70.0}
    )
    assert result["step_id"] == "cost_menu"
    result = await go(hass, result, "cost_save")

    rates = entry.options[CONF_COST_SCHEDULES][NMI]["rates"]
    assert [rate["name"] for rate in rates] == ["Peak", "Off-peak"]
    assert (rates[0]["price"], rates[0]["limit"], rates[0]["price_above"]) == (
        60.0,
        4.0,
        70.0,
    )
    assert rates[1] == other


async def test_adding_after_editing_adds(hass: HomeAssistant) -> None:
    """Adding a rate after an edit does not overwrite the edited one."""
    entry = make_entry(
        hass, {**OPTIONS, CONF_COST_SCHEDULES: {NMI: {"rates": [{**PEAK}]}}}
    )
    result = await go(hass, await open_cost_menu(hass, entry), "edit_rate")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"rate": "0"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], PEAK)
    result = await go(hass, result, "add_rate")
    assert result["step_id"] == "add_rate"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**PEAK, "name": "Second"}
    )
    result = await go(hass, result, "cost_save")
    names = [r["name"] for r in entry.options[CONF_COST_SCHEDULES][NMI]["rates"]]
    assert names == ["Peak", "Second"]


async def test_remove_a_rate(hass: HomeAssistant) -> None:
    """Chosen rates are removed, and an empty schedule is not kept."""
    entry = make_entry(
        hass,
        {**OPTIONS, CONF_COST_SCHEDULES: {NMI: {"rates": [{**PEAK}]}}},
    )
    result = await open_cost_menu(hass, entry)
    assert "remove_rate" in result["menu_options"]
    result = await go(hass, result, "remove_rate")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"rates": ["0"]}
    )
    assert result["step_id"] == "cost_menu"
    result = await go(hass, result, "cost_save")
    assert CONF_COST_SCHEDULES not in entry.options


async def test_choose_between_meters(hass: HomeAssistant) -> None:
    """With several meters, the meter is chosen first and schedules are separate."""
    entry = make_entry(hass, {**OPTIONS, CONF_NMIS: [NMI, NMI_2]})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await go(hass, result, "cost")
    assert result["step_id"] == "cost_schedules"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter": NMI_2}
    )
    assert result["step_id"] == "cost_menu"
    assert "cost_schedules" in result["menu_options"]
    result = await go(hass, result, "supply_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"supply_charge": 0.9}
    )
    result = await go(hass, result, "cost_save")
    assert entry.options[CONF_COST_SCHEDULES] == {NMI_2: {"supply_charge": 0.9}}


async def test_editing_meters_keeps_schedules(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Changing meters and channels does not lose the cost schedules."""
    portal.assignments = [interval_meter(NMI, "Home"), interval_meter(NMI_2, "Pump")]
    schedules = {NMI: {"rates": [{**PEAK}]}, NMI_2: {"supply_charge": 1.0}}
    entry = make_entry(hass, {**OPTIONS, CONF_COST_SCHEDULES: schedules})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await go(hass, result, "edit_meters")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NMIS: [NMI]}
    )
    assert result["step_id"] == "channels"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {key: key.default() for key in result["data_schema"].schema} | {},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_COST_SCHEDULES] == {NMI: schedules[NMI]}


async def test_add_and_remove_charges_and_demand(hass: HomeAssistant) -> None:
    """Fixed charges, demand charges and settings are saved and removable."""
    entry = make_entry(hass)
    result = await open_cost_menu(hass, entry)
    assert "remove_charge" not in result["menu_options"]
    assert "remove_demand" not in result["menu_options"]

    result = await go(hass, result, "add_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Metering", "amount": 3.0, "period": "month"}
    )
    result = await go(hass, result, "add_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Access", "amount": 1.0, "period": "day"}
    )
    result = await go(hass, result, "add_demand")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Capacity",
            "price": 1.5,
            "start": "16:00:00",
            "end": "21:00:00",
            "days": "weekdays",
            "basis": "month",
            "measure": "highest",
            "months": ["11", "12", "1", "2", "3"],
            "minimum": 300.0,
        },
    )
    result = await go(hass, result, "cost_settings")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"gst": True, "power_factor": 0.9}
    )
    lines = result["description_placeholders"]["rates"]
    assert "Metering: $3 a month" in lines
    assert "Access: $1 a day" in lines
    assert (
        "Capacity: $1.5/kVA a month on the monthly peak (highest half hour), "
        "16:00-21:00, weekdays, months 1, 2, 3, 11, 12, at least 300 kVA"
    ) in lines
    assert "GST is added" in lines
    assert "Power factor 0.9" in lines

    result = await go(hass, result, "remove_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"items": ["0"]}
    )
    result = await go(hass, result, "cost_save")

    schedule = entry.options[CONF_COST_SCHEDULES][NMI]
    assert [charge["name"] for charge in schedule["charges"]] == ["Access"]
    assert schedule["demand"][0]["price"] == 1.5
    assert schedule["demand"][0]["months"] == [1, 2, 3, 11, 12]
    assert schedule["demand"][0]["minimum"] == 300.0
    assert schedule["demand"][0]["measure"] == "highest"
    assert schedule["gst"] is True
    assert schedule["power_factor"] == 0.9


async def test_only_demand_is_enough_to_save(hass: HomeAssistant) -> None:
    """A schedule with nothing but a charge is kept."""
    entry = make_entry(hass)
    result = await go(hass, await open_cost_menu(hass, entry), "add_charge")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Access", "amount": 1.0, "period": "day"}
    )
    await go(hass, result, "cost_save")
    assert entry.options[CONF_COST_SCHEDULES][NMI]["charges"][0]["name"] == "Access"


IMPORT_FILE = """
{
  "supply_charge": 1.0,
  "rates": [
    {"name": "Peak", "channel": "E1", "price": 40, "start": "16:00", "end": "21:00"},
    {"name": "Off-peak", "channel": "E1", "price": 20}
  ],
  "charges": [{"name": "Access", "amount": 2.0}]
}
"""


async def test_import_replaces_the_schedule(hass: HomeAssistant) -> None:
    """Pasting a file replaces what the meter had, and shows what was read."""
    entry = make_entry(
        hass,
        {**OPTIONS, CONF_COST_SCHEDULES: {NMI: {"rates": [{**PEAK}], "gst": True}}},
    )
    result = await go(hass, await open_cost_menu(hass, entry), "import_rates")
    assert result["step_id"] == "import_rates"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"schedule": "nonsense"}
    )
    assert result["errors"] == {"base": "import_failed"}
    assert "not valid JSON" in result["description_placeholders"]["problem"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"schedule": IMPORT_FILE}
    )
    assert result["step_id"] == "cost_menu"
    assert "Off-peak (General): 20 c/kWh" in result["description_placeholders"]["rates"]
    result = await go(hass, result, "cost_save")

    schedule = entry.options[CONF_COST_SCHEDULES][NMI]
    assert [rate["name"] for rate in schedule["rates"]] == ["Peak", "Off-peak"]
    assert schedule["supply_charge"] == 1.0
    assert schedule["charges"] == [{"name": "Access", "amount": 2.0, "period": "day"}]
    assert "gst" not in schedule


async def test_import_for_another_meter_is_refused(hass: HomeAssistant) -> None:
    """A file naming a different meter is not imported."""
    entry = make_entry(hass)
    result = await go(hass, await open_cost_menu(hass, entry), "import_rates")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"schedule": '{"meter": "999", "supply_charge": 1}'}
    )
    assert result["errors"] == {"base": "import_failed"}
    assert "meter 999" in result["description_placeholders"]["problem"]
