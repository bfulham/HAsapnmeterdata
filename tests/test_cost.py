"""Tests for pricing energy with a cost schedule."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.sapnmeterdata.cost import (
    Charge,
    CostSchedule,
    DemandCharge,
    Rate,
    ScheduleImportError,
    add_fixed_charges,
    apply_gst,
    daily_fixed_cost,
    demand_costs,
    import_schedule,
    parse_schedule,
    price_channel,
    schedule_signature,
)
from custom_components.sapnmeterdata.series import day_start_utc

ADELAIDE = ZoneInfo("Australia/Adelaide")
HOUR = timedelta(hours=1)
# A Tuesday, and the Saturday after it.
TUESDAY = date(2026, 12, 8)
SATURDAY = date(2026, 12, 12)


def hours(start: datetime, kwh: list[float]) -> dict[datetime, float]:
    """Return consecutive hours of energy from ``start``."""
    return {start + n * HOUR: value for n, value in enumerate(kwh)}


def utc_day(day: date, kwh: float = 1.0) -> dict[datetime, float]:
    """Return a calendar day of UTC hours with equal energy."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return hours(start, [kwh] * 24)


def total(costs: dict[datetime, float]) -> float:
    return round(sum(costs.values()), 6)


def test_flat_rate() -> None:
    """A rate with no window covers every hour."""
    schedule = CostSchedule((Rate("E1", "Flat", 30.0),))
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert set(costs.values()) == {0.30}
    assert total(costs) == pytest.approx(7.20)


def test_peak_and_off_peak() -> None:
    """The narrower peak window wins over an all-day rate."""
    schedule = CostSchedule(
        (
            Rate("E1", "Off-peak", 20.0),
            Rate("E1", "Peak", 50.0, start=16 * 60, end=21 * 60),
        )
    )
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert total(costs) == pytest.approx(5 * 0.50 + 19 * 0.20)


def test_shoulder_weekdays_and_weekends() -> None:
    """Weekday-only rates leave weekends to the broader rate."""
    schedule = CostSchedule(
        (
            Rate("E1", "Off-peak", 20.0),
            Rate("E1", "Shoulder", 30.0, 7 * 60, 16 * 60, "weekdays"),
            Rate("E1", "Peak", 50.0, 16 * 60, 21 * 60),
        )
    )
    weekday = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    weekend = price_channel(schedule, "E1", utc_day(SATURDAY), UTC)
    assert total(weekday) == pytest.approx(9 * 0.30 + 5 * 0.50 + 10 * 0.20)
    assert total(weekend) == pytest.approx(5 * 0.50 + 19 * 0.20)


def test_overnight_window() -> None:
    """A window that ends before it starts runs overnight."""
    schedule = CostSchedule(
        (
            Rate("E1", "Day", 40.0),
            Rate("E1", "Night", 10.0, start=22 * 60, end=6 * 60),
        )
    )
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert total(costs) == pytest.approx(8 * 0.10 + 16 * 0.40)


def test_equally_narrow_rates_prefer_the_earlier() -> None:
    """The first of two identical windows is used."""
    schedule = CostSchedule((Rate("E1", "A", 10.0), Rate("E1", "B", 99.0)))
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert set(costs.values()) == {0.10}


def test_hour_straddling_a_window_edge_is_split() -> None:
    """Adelaide is UTC+9:30 in June, so 06:00 UTC is 15:30 local."""
    schedule = CostSchedule(
        (
            Rate("E1", "Off-peak", 20.0),
            Rate("E1", "Peak", 60.0, start=16 * 60, end=21 * 60),
        )
    )
    start = datetime(2026, 6, 9, 6, tzinfo=UTC)
    costs = price_channel(schedule, "E1", {start: 2.0}, ADELAIDE)
    assert costs[start] == pytest.approx(1.0 * 0.20 + 1.0 * 0.60)


def test_limit_changes_the_price_within_a_day() -> None:
    """The first kWh of the day earn one price and the rest another."""
    schedule = CostSchedule((Rate("B1", "Feed-in", 8.0, limit=10.0, price_above=2.0),))
    day = day_start_utc(TUESDAY)
    costs = price_channel(schedule, "B1", hours(day, [1.0] * 24), UTC)
    assert total(costs) == pytest.approx(10 * 0.08 + 14 * 0.02)


def test_limit_applies_within_a_single_hour() -> None:
    """An hour that crosses the limit is split."""
    schedule = CostSchedule((Rate("B1", "Feed-in", 8.0, limit=1.0, price_above=2.0),))
    start = day_start_utc(TUESDAY)
    costs = price_channel(schedule, "B1", {start: 3.0}, UTC)
    assert costs[start] == pytest.approx(0.08 + 2 * 0.02)


def test_limit_resets_each_nem_day() -> None:
    """The count starts again at midnight NEM time (14:00 UTC)."""
    schedule = CostSchedule((Rate("B1", "Feed-in", 8.0, limit=2.0, price_above=1.0),))
    start = day_start_utc(TUESDAY) + 22 * HOUR  # Last two hours of the day.
    data = hours(start, [2.0, 0.0, 2.0, 0.0])  # Then the first of the next.
    costs = price_channel(schedule, "B1", data, UTC)
    assert costs[start] == pytest.approx(0.16)
    assert costs[start + 2 * HOUR] == pytest.approx(0.16)


def test_limit_counts_each_rate_separately() -> None:
    """A rate's limit is used up only by the energy that rate prices."""
    schedule = CostSchedule(
        (
            Rate("E1", "Off-peak", 20.0),
            Rate("E1", "Peak", 50.0, 16 * 60, 21 * 60, limit=2.0, price_above=90.0),
        )
    )
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert total(costs) == pytest.approx(19 * 0.20 + 2 * 0.50 + 3 * 0.90)


def test_hours_without_a_rate_cost_nothing() -> None:
    """Gaps in the schedule are not charged."""
    schedule = CostSchedule((Rate("E1", "Peak", 50.0, 16 * 60, 21 * 60),))
    costs = price_channel(schedule, "E1", utc_day(TUESDAY), UTC)
    assert total(costs) == pytest.approx(5 * 0.50)


def test_other_channels_are_not_priced() -> None:
    """A channel with no rates produces no costs."""
    schedule = CostSchedule((Rate("E1", "Flat", 30.0),))
    assert price_channel(schedule, "E2", utc_day(TUESDAY), UTC) == {}


def test_supply_charge_is_spread_over_the_day() -> None:
    """Each hour with data carries a 24th of the daily charge."""
    hours_with_data = list(utc_day(TUESDAY))
    schedule = CostSchedule((), supply_charge=1.2)
    costs = add_fixed_charges({}, hours_with_data, schedule)
    assert set(costs.values()) == {0.05}
    existing = add_fixed_charges({hours_with_data[0]: 0.30}, hours_with_data, schedule)
    assert existing[hours_with_data[0]] == pytest.approx(0.35)


def test_parse_schedule() -> None:
    """Saved options become rates, skipping any that cannot be read."""
    schedule = parse_schedule(
        {
            "supply_charge": 1.1,
            "rates": [
                {
                    "channel": "E1",
                    "name": "Peak",
                    "price": 50,
                    "start": "16:00:00",
                    "end": "21:00:00",
                    "days": "weekdays",
                },  # fmt: skip
                {"channel": "B1", "price": 8, "limit": 10, "price_above": 2},
                {"channel": "E1", "price": "not a number"},
                {"name": "No channel", "price": 1},
            ],
        }
    )
    assert schedule is not None
    assert schedule.supply_charge == 1.1
    assert schedule.channels == {"E1", "B1"}
    peak, feed_in = schedule.rates
    assert (peak.start, peak.end, peak.days) == (16 * 60, 21 * 60, "weekdays")
    assert (feed_in.limit, feed_in.price_above) == (10.0, 2.0)


@pytest.mark.parametrize("raw", [None, {}, {"rates": []}, {"supply_charge": 0}])
def test_empty_schedule_is_none(raw: dict | None) -> None:
    """Nothing to charge means no schedule."""
    assert parse_schedule(raw) is None


def test_signature_changes_with_the_schedule() -> None:
    """Any change to a rate or the charge gives a new signature."""
    base = parse_schedule({"rates": [{"channel": "E1", "price": 30}]})
    same = parse_schedule({"rates": [{"channel": "E1", "price": 30}]})
    other = parse_schedule({"rates": [{"channel": "E1", "price": 31}]})
    assert schedule_signature(base) == schedule_signature(same)
    assert schedule_signature(base) != schedule_signature(other)
    assert schedule_signature(base, "AUD") != schedule_signature(base, "USD")
    assert schedule_signature(None) != schedule_signature(base)


def test_other_charges_by_the_day_and_month() -> None:
    """Fixed charges add up, with a monthly one spread over the month's days."""
    schedule = CostSchedule(
        (),
        supply_charge=1.0,
        charges=(Charge("Access", 0.5), Charge("Metering", 3.1, "month")),
    )
    assert daily_fixed_cost(schedule, TUESDAY) == pytest.approx(
        1.6, abs=1e-4
    )  # 31-day month
    assert daily_fixed_cost(schedule, date(2026, 2, 10)) == pytest.approx(
        1.5 + 3.1 / 28
    )
    costs = add_fixed_charges({}, list(utc_day(TUESDAY)), schedule)
    assert total(costs) == pytest.approx(1.6, abs=1e-4)


def test_gst_is_added_to_costs() -> None:
    """GST is a tenth on top."""
    assert apply_gst({datetime(2026, 12, 8, tzinfo=UTC): 2.0}) == {
        datetime(2026, 12, 8, tzinfo=UTC): 2.2
    }


def load_with_peak(day: date, peak_hour: int, peak: float) -> dict[datetime, float]:
    """Return a day of 1 kWh hours with one hour (UTC) of ``peak`` kWh."""
    load = utc_day(day)
    load[datetime(day.year, day.month, day.day, peak_hour, tzinfo=UTC)] = peak
    return load


def test_demand_charge_uses_the_highest_hour_in_its_times() -> None:
    """The month's highest hour inside the window sets the charge."""
    window = dict(start=0, end=12 * 60)
    schedule = CostSchedule((), demand=(DemandCharge("Capacity", 2.0, **window),))
    load = load_with_peak(TUESDAY, 10, 4.0)
    load[datetime(2026, 12, 8, 15, tzinfo=UTC)] = 9.0  # Outside the window.
    costs = demand_costs(schedule, load, UTC)
    assert total(costs) == pytest.approx(8.0, abs=1e-4)
    assert len(costs) == 24


def test_demand_charge_converts_kw_to_kva() -> None:
    """A power factor below one raises the kVA."""
    schedule = CostSchedule(
        (), demand=(DemandCharge("Capacity", 2.0),), power_factor=0.8
    )
    costs = demand_costs(schedule, load_with_peak(TUESDAY, 10, 4.0), UTC)
    assert total(costs) == pytest.approx(10.0, abs=1e-4)


def test_yearly_demand_keeps_the_highest_month() -> None:
    """A yearly charge holds a high month's demand in the months after it."""
    monthly = CostSchedule((), demand=(DemandCharge("Capacity", 1.0),))
    yearly = CostSchedule((), demand=(DemandCharge("Capacity", 1.0, basis="year"),))
    january = load_with_peak(date(2026, 1, 14), 5, 6.0)
    march = load_with_peak(date(2026, 3, 14), 5, 2.0)
    load = {**january, **march}
    spread = lambda schedule, month: sum(  # noqa: E731
        value
        for hour, value in demand_costs(schedule, load, UTC).items()
        if hour.month == month
    )
    assert spread(monthly, 3) == pytest.approx(2.0, abs=1e-4)
    assert spread(yearly, 3) == pytest.approx(6.0, abs=1e-4)
    assert spread(yearly, 1) == pytest.approx(6.0, abs=1e-4)


def test_parse_schedule_with_charges_and_demand() -> None:
    """Saved charges, demand, GST and power factor are read."""
    schedule = parse_schedule(
        {
            "rates": [],
            "charges": [
                {"name": "Metering", "amount": 3.0, "period": "month"},
                {"amount": "bad"},
            ],
            "demand": [
                {"name": "Cap", "price": 1.5, "start": "07:00:00", "end": "21:00:00"}
            ],
            "gst": True,
            "power_factor": 0.9,
        }
    )
    assert schedule is not None
    assert schedule.charges == (Charge("Metering", 3.0, "month"),)
    assert schedule.demand == (DemandCharge("Cap", 1.5, 7 * 60, 21 * 60),)
    assert schedule.gst
    assert schedule.power_factor == 0.9
    assert schedule.has_fixed_costs


def test_other_settings_change_the_signature() -> None:
    """Editing a charge or GST rebuilds the costs."""
    base = {"rates": [{"channel": "E1", "price": 30}]}
    variants = [
        {**base, "charges": [{"name": "A", "amount": 1.0}]},
        {**base, "demand": [{"name": "A", "price": 1.0}]},
        {**base, "gst": True},
        {**base, "power_factor": 0.9},
    ]
    signatures = {schedule_signature(parse_schedule(v)) for v in [base, *variants]}
    assert len(signatures) == 5


CHANNELS = {"E1": "General", "B1": "Solar"}
IMPORT = """
{
  "meter": "20012345678",
  "supply_charge": 1.0,
  "gst": true,
  "power_factor": 0.95,
  "rates": [
    {"name": "Peak", "channel": "E1", "price": 40, "start": "16:00", "end": "21:00",
     "days": "weekdays"},
    {"name": "Off-peak", "channel": "E1", "price": 20},
    {"name": "Feed-in", "channel": "B1", "price": 5, "limit": 8, "price_above": 2}
  ],
  "charges": [{"name": "Metering", "amount": 3.0, "period": "month"}],
  "demand": [{"name": "Capacity", "price": 1.5, "start": "16:00", "end": "21:00",
              "days": "weekdays", "basis": "year"}]
}
"""


def test_import_schedule() -> None:
    """A file becomes a schedule in the form saved in the options."""
    schedule = import_schedule(IMPORT, CHANNELS, "20012345678")
    assert schedule["supply_charge"] == 1.0
    assert schedule["gst"] is True
    assert schedule["power_factor"] == 0.95
    assert schedule["rates"][0] == {
        "name": "Peak",
        "channel": "E1",
        "price": 40.0,
        "days": "weekdays",
        "start": "16:00:00",
        "end": "21:00:00",
    }
    assert schedule["rates"][1]["start"] == schedule["rates"][1]["end"] == "00:00:00"
    assert schedule["rates"][2]["limit"] == 8.0
    assert schedule["charges"] == [
        {"name": "Metering", "amount": 3.0, "period": "month"}
    ]
    assert schedule["demand"][0]["basis"] == "year"
    # What was imported is what pricing reads back.
    parsed = parse_schedule(schedule)
    assert parsed is not None
    assert len(parsed.rates) == 3
    assert parsed.demand[0].start == 16 * 60


def one_rate(**changes: object) -> str:
    """Return a file holding a single rate with ``changes`` applied."""
    rate = {"name": "X", "channel": "E1", "price": 1, **changes}
    return json.dumps({"rates": [rate]})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("not json", "not valid JSON"),
        ("[]", "JSON object"),
        ('{"meter": "999", "rates": []}', "meter 999"),
        (one_rate(channel="E9"), "channel 'E9'"),
        (one_rate(name=""), "needs a name"),
        (one_rate(price=None), "'price'"),
        (one_rate(price="1"), "must be a number"),
        (one_rate(days="x"), "days"),
        (one_rate(start="late"), "time"),
        (one_rate(limit=5), "price_above"),
        ('{"charges": [{"name": "X", "amount": 1, "period": "year"}]}', "period"),
        ('{"power_factor": 2, "supply_charge": 1}', "power_factor"),
        ("{}", "no rates or charges"),
    ],
)
def test_import_rejects(text: str, message: str) -> None:
    """A file that cannot be used says what is wrong."""
    with pytest.raises(ScheduleImportError, match=message):
        import_schedule(text, CHANNELS, "20012345678")


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def halves(day: date, kw: float) -> dict[datetime, float]:
    """Return a day of half hours drawing ``kw`` kilowatts."""
    return {at(day, h, m): kw / 2 for h in range(24) for m in (0, 30)}


def test_demand_uses_exact_half_hours_over_hourly_energy() -> None:
    """A short spike counts in full, not averaged over its hour."""
    schedule = CostSchedule((), demand=(DemandCharge("Capacity", 2.0),))
    load = utc_day(TUESDAY)  # 1 kW all day
    spike = {at(TUESDAY, 10): 1.0, at(TUESDAY, 10, 30): 0.0}  # 2 kW then 0
    assert total(demand_costs(schedule, load, UTC)) == pytest.approx(2.0, abs=1e-4)
    exact = demand_costs(schedule, load, UTC, spike)
    assert total(exact) == pytest.approx(4.0, abs=1e-4)


def test_daily_average_demand_is_the_highest_day() -> None:
    """The measure can be each day's average over the times, not one peak."""
    window = dict(start=17 * 60, end=21 * 60)
    load = {**utc_day(TUESDAY), **utc_day(TUESDAY + timedelta(days=1))}
    slots = {**halves(TUESDAY, 1.0), **halves(TUESDAY + timedelta(days=1), 1.0)}
    for minute in (0, 30):  # One hour of 5 kW in the 4-hour window.
        slots[at(TUESDAY, 18, minute)] = 2.5
    highest = CostSchedule((), demand=(DemandCharge("P", 1.0, **window),))
    average = CostSchedule(
        (),
        demand=(DemandCharge("P", 1.0, **window, measure="daily_average"),),
    )
    assert total(demand_costs(highest, load, UTC, slots)) == pytest.approx(
        5.0, abs=1e-4
    )
    # (3 hours at 1 kW + 1 hour at 5 kW) / 4 hours = 2 kW.
    assert total(demand_costs(average, load, UTC, slots)) == pytest.approx(
        2.0, abs=1e-4
    )


def test_demand_can_be_limited_to_some_months() -> None:
    """Only the chosen months set the peak."""
    december = date(2026, 12, 8)
    june = date(2026, 6, 9)
    load = {**load_with_peak(december, 10, 3.0), **load_with_peak(june, 10, 8.0)}
    summer = (11, 12, 1, 2, 3)
    monthly = CostSchedule((), demand=(DemandCharge("P", 1.0, months=summer),))

    def month_total(month: int) -> float:
        costs = demand_costs(monthly, load, UTC)
        return sum(v for hour, v in costs.items() if hour.month == month)

    assert month_total(12) == pytest.approx(3.0, abs=1e-4)
    assert month_total(6) == pytest.approx(0.0, abs=1e-4)


def test_yearly_peak_carries_through_the_following_months() -> None:
    """Later months pay a yearly peak set earlier, within twelve months."""
    summer = (11, 12, 1, 2, 3)
    load = {
        **load_with_peak(date(2026, 1, 13), 10, 6.0),
        **load_with_peak(date(2026, 6, 9), 10, 9.0),  # Outside the months.
    }
    schedule = CostSchedule(
        (), demand=(DemandCharge("P", 1.0, basis="year", months=summer),)
    )
    costs = demand_costs(schedule, load, UTC)
    june = sum(v for hour, v in costs.items() if hour.month == 6)
    assert june == pytest.approx(6.0, abs=1e-4)


def test_minimum_demand_covers_a_peak_before_the_data() -> None:
    """A yearly charge bills at least the minimum."""
    schedule = CostSchedule(
        (), demand=(DemandCharge("P", 2.0, basis="year", minimum=5.0),)
    )
    costs = demand_costs(schedule, load_with_peak(TUESDAY, 10, 1.0), UTC)
    assert total(costs) == pytest.approx(10.0, abs=1e-4)


def test_parse_and_import_the_new_demand_fields() -> None:
    """Months, measure and minimum survive an import and a parse."""
    text = json.dumps(
        {
            "demand": [
                {
                    "name": "Peak",
                    "price": 1.0,
                    "measure": "daily_average",
                    "months": [3, 1, 2, 3],
                    "minimum": 250,
                }
            ]
        }
    )
    saved = import_schedule(text, CHANNELS, "20012345678")
    assert saved["demand"][0]["months"] == [1, 2, 3]
    parsed = parse_schedule(saved)
    assert parsed is not None
    charge = parsed.demand[0]
    assert (charge.months, charge.measure, charge.minimum) == (
        (1, 2, 3),
        "daily_average",
        250.0,
    )
    for bad in ([0], [13], ["1"], "1", [True]):
        with pytest.raises(ScheduleImportError, match="months"):
            import_schedule(
                json.dumps({"demand": [{"name": "P", "price": 1, "months": bad}]}),
                CHANNELS,
                "20012345678",
            )
    with pytest.raises(ScheduleImportError, match="measure"):
        import_schedule(
            json.dumps({"demand": [{"name": "P", "price": 1, "measure": "x"}]}),
            CHANNELS,
            "20012345678",
        )
