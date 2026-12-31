"""Tests for the cost statistics written alongside the energy statistics."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from custom_components.sapnmeterdata.const import CONF_COST_SCHEDULES
from custom_components.sapnmeterdata.series import NEM_TIME
from custom_components.sapnmeterdata.statistics import cost_statistic_id

from .common import FIRST, LATEST, NMI, ONE_DAY, OPTIONS, FakePortal, async_setup
from .test_coordinator import assert_consistent, async_rows, async_sync, hours

pytestmark = pytest.mark.usefixtures("integration", "frozen_time", "adelaide")

E1_COST = cost_statistic_id(NMI, "E1", "cost")
B1_COMPENSATION = cost_statistic_id(NMI, "B1", "compensation")


def flat(channel: str, price: float, **extra: Any) -> dict[str, Any]:
    """Return an all-day rate."""
    return {"channel": channel, "name": f"{channel} rate", "price": price, **extra}


def options(schedule: dict[str, Any]) -> dict[str, Any]:
    """Return the entry options with ``schedule`` for the test meter."""
    return {**OPTIONS, CONF_COST_SCHEDULES: {NMI: schedule}}


@pytest.fixture
async def adelaide(hass: HomeAssistant) -> None:
    """Price in Adelaide time."""
    await hass.config.async_set_time_zone("Australia/Adelaide")


async def test_costs_are_written_for_every_priced_channel(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Consumption gets a cost, solar a compensation, from the same hours."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)  # 0.12 kWh an hour
    portal.add(NMI, "B1", FIRST, LATEST, kwh=0.02)  # 0.24 kWh an hour
    await async_setup(
        hass,
        options(
            {
                "supply_charge": 1.2,
                "rates": [flat("E1", 30.0), flat("B1", 8.0)],
            }
        ),
    )

    cost = await async_rows(hass, E1_COST)
    assert [start for start, _, _ in cost] == hours(FIRST, LATEST)
    assert {round(state, 6) for _, state, _ in cost} == {round(0.12 * 0.30 + 0.05, 6)}
    assert_consistent(cost)
    compensation = await async_rows(hass, B1_COMPENSATION)
    assert {round(state, 6) for _, state, _ in compensation} == {round(0.24 * 0.08, 6)}
    assert_consistent(compensation)


async def test_daily_limit_prices_solar_in_tiers(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Each day's first kWh earn the higher feed-in rate."""
    portal.add(NMI, "B1", FIRST, LATEST, kwh=0.02)  # 5.76 kWh a day
    await async_setup(
        hass,
        options({"rates": [flat("B1", 8.0, limit=1.0, price_above=2.0)]}),
    )

    rows = await async_rows(hass, B1_COMPENSATION)
    first_day = sum(state for _, state, _ in rows[:24])
    assert first_day == pytest.approx(1.0 * 0.08 + 4.76 * 0.02)
    second_day = sum(state for _, state, _ in rows[24:48])
    assert second_day == pytest.approx(first_day)


async def test_new_day_adds_costs(
    hass: HomeAssistant,
    portal: FakePortal,
    frozen_time: FrozenDateTimeFactory,
) -> None:
    """A synced day is priced and joins the running total."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)
    entry = await async_setup(hass, options({"rates": [flat("E1", 30.0)]}))

    frozen_time.tick(ONE_DAY)
    portal.add(NMI, "E1", LATEST + ONE_DAY, LATEST + ONE_DAY, kwh=0.03)
    await async_sync(hass, entry)

    rows = await async_rows(hass, E1_COST)
    assert [start for start, _, _ in rows] == hours(FIRST, LATEST + ONE_DAY)
    assert rows[-1][1] == pytest.approx(0.36 * 0.30)
    assert_consistent(rows)


async def test_changing_the_schedule_rebuilds_costs(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """New prices are applied to the whole history."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)
    entry = await async_setup(hass, options({"rates": [flat("E1", 30.0)]}))
    assert {round(s, 6) for _, s, _ in await async_rows(hass, E1_COST)} == {0.036}

    hass.config_entries.async_update_entry(
        entry, options=options({"rates": [flat("E1", 40.0)]})
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    rows = await async_rows(hass, E1_COST)
    assert len(rows) == 100 * 24
    assert {round(state, 6) for _, state, _ in rows} == {0.048}
    assert_consistent(rows)


async def test_removing_the_schedule_removes_costs(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Cost statistics are cleared when the schedule goes."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)
    entry = await async_setup(hass, options({"rates": [flat("E1", 30.0)]}))
    assert await async_rows(hass, E1_COST)

    hass.config_entries.async_update_entry(entry, options=OPTIONS)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert await async_rows(hass, E1_COST) == []


async def test_no_schedule_writes_no_costs(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """Meters without a schedule behave as before."""
    portal.add(NMI, "E1", FIRST, LATEST)
    await async_setup(hass)
    assert await async_rows(hass, E1_COST) == []


async def test_other_charges_and_gst(hass: HomeAssistant, portal: FakePortal) -> None:
    """Fixed charges join the consumption cost, and GST skips feed-in credits."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)  # 0.12 kWh an hour
    portal.add(NMI, "B1", FIRST, LATEST, kwh=0.02)  # 0.24 kWh an hour
    await async_setup(
        hass,
        options(
            {
                "supply_charge": 1.2,
                "charges": [{"name": "Access", "amount": 2.4, "period": "day"}],
                "gst": True,
                "rates": [flat("E1", 30.0), flat("B1", 8.0)],
            }
        ),
    )

    cost = await async_rows(hass, E1_COST)
    expected = (0.12 * 0.30 + 1.2 / 24 + 2.4 / 24) * 1.1
    assert {round(state, 6) for _, state, _ in cost} == {round(expected, 6)}
    compensation = await async_rows(hass, B1_COMPENSATION)
    assert {round(state, 6) for _, state, _ in compensation} == {round(0.24 * 0.08, 6)}


async def test_demand_charge_is_charged_once_a_month(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """A flat load costs its demand once for every month it spans."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)  # a steady 0.12 kW
    await async_setup(hass, options({"demand": [{"name": "Capacity", "price": 10.0}]}))

    rows = await async_rows(hass, E1_COST)
    assert len(rows) == 100 * 24
    months = {(start.year, start.month) for start, _, _ in rows}
    # Each month contributes 0.12 kW x $10, so the running total ends there.
    assert rows[-1][2] == pytest.approx(0.12 * 10.0 * len(months), abs=0.05)


async def test_demand_uses_the_half_hour_readings(
    hass: HomeAssistant, portal: FakePortal
) -> None:
    """A spike inside one half hour sets the month's demand in full."""
    portal.add(NMI, "E1", FIRST, LATEST, kwh=0.01)  # a steady 0.12 kW
    values = portal.data[(NMI, "E1")][date(2026, 9, 10)][0]
    for index in range(120, 126):  # One half hour at 0.1 kWh an interval.
        values[index] = 0.1
    await async_setup(hass, options({"demand": [{"name": "Capacity", "price": 10.0}]}))

    rows = await async_rows(hass, E1_COST)
    september = sum(
        state for start, state, _ in rows if start.astimezone(NEM_TIME).month == 9
    )
    # 0.6 kWh in half an hour is 1.2 kW, not the hour's 0.66.
    assert september == pytest.approx(1.2 * 10.0, abs=0.01)
