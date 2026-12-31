"""Price hourly energy with a meter's cost schedule.

A schedule holds rates for each channel. A rate has a price in cents per kWh,
a time window and a choice of days, and may change price once a daily kWh
limit is reached. Windows are in Home Assistant's time zone. Energy is
recorded per UTC hour, so an hour that straddles a window edge is split by
the minutes either side, assuming even use within the hour.

When rates overlap, the narrowest one wins (the fewest minutes per week), and
the earlier one if they are equally narrow. A broad "off-peak" rate therefore
covers whatever the peak and shoulder rates leave over.

Daily limits count the kWh a rate has priced since the start of the NEM day,
so energy up to the limit is charged ``price`` and the rest ``price_above``.
"""

from __future__ import annotations

import calendar
import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from .const import (
    CHARGE_PERIOD_DAY,
    CHARGE_PERIOD_MONTH,
    CHARGE_PERIODS,
    CONF_CHARGE_AMOUNT,
    CONF_CHARGE_NAME,
    CONF_CHARGE_PERIOD,
    CONF_CHARGES,
    CONF_DEMAND,
    CONF_DEMAND_BASIS,
    CONF_DEMAND_MEASURE,
    CONF_DEMAND_MINIMUM,
    CONF_DEMAND_MONTHS,
    CONF_DEMAND_PRICE,
    CONF_GST,
    CONF_POWER_FACTOR,
    CONF_RATE_CHANNEL,
    CONF_RATE_DAYS,
    CONF_RATE_END,
    CONF_RATE_LIMIT,
    CONF_RATE_NAME,
    CONF_RATE_PRICE,
    CONF_RATE_PRICE_ABOVE,
    CONF_RATE_START,
    CONF_RATES,
    CONF_SUPPLY_CHARGE,
    DEMAND_BASES,
    DEMAND_BASIS_MONTH,
    DEMAND_BASIS_YEAR,
    DEMAND_MEASURE_AVERAGE,
    DEMAND_MEASURE_HIGHEST,
    DEMAND_MEASURES,
    GST_RATE,
    RATE_DAYS,
    RATE_DAYS_ALL,
    RATE_DAYS_WEEKDAYS,
    RATE_DAYS_WEEKENDS,
)
from .series import NEM_TIME, PRECISION

MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
# Changing how costs are calculated rebuilds every saved cost statistic.
COST_VERSION = 2


def parse_minutes(value: str) -> int:
    """Return the minute of the day for ``HH:MM`` or ``HH:MM:SS``."""
    hours, minutes = (int(part) for part in value.split(":")[:2])
    if not (0 <= hours <= 24 and 0 <= minutes < 60):
        raise ValueError(f"Not a time of day: {value}")
    return min(hours * 60 + minutes, MINUTES_PER_DAY)


@dataclass(frozen=True, slots=True)
class Rate:
    """One price for a channel at certain times of day."""

    channel: str
    name: str
    price: float
    start: int = 0
    end: int = 0
    days: str = RATE_DAYS_ALL
    limit: float | None = None
    price_above: float | None = None

    def weekly_minutes(self) -> list[int]:
        """Return every minute of the week (Monday 00:00 is 0) this rate covers."""
        if self.days == RATE_DAYS_WEEKDAYS:
            weekdays = range(5)
        elif self.days == RATE_DAYS_WEEKENDS:
            weekdays = range(5, 7)
        else:
            weekdays = range(7)
        if self.start == self.end:
            window = range(MINUTES_PER_DAY)
        elif self.start < self.end:
            window = range(self.start, self.end)
        else:
            # Overnight: late evening and early morning of the same day.
            window = [*range(self.start, MINUTES_PER_DAY), *range(self.end)]
        return [day * MINUTES_PER_DAY + minute for day in weekdays for minute in window]


@dataclass(frozen=True, slots=True)
class Charge:
    """A fixed charge, such as an access or metering charge."""

    name: str
    amount: float
    period: str = CHARGE_PERIOD_DAY


@dataclass(frozen=True, slots=True)
class DemandCharge:
    """A charge on the highest demand, in dollars per kVA each month."""

    name: str
    price: float
    start: int = 0
    end: int = 0
    days: str = RATE_DAYS_ALL
    basis: str = DEMAND_BASIS_MONTH
    # Months of the year in which demand is measured (empty: all of them).
    months: tuple[int, ...] = ()
    measure: str = DEMAND_MEASURE_HIGHEST
    # Demand to bill at least, for a peak set before the data starts.
    minimum: float = 0.0

    def window(self) -> Rate:
        """Return the times of day the demand is measured, as a rate."""
        return Rate("", self.name, 0.0, self.start, self.end, self.days)


@dataclass(frozen=True, slots=True)
class CostSchedule:
    """The rates and other charges for one meter."""

    rates: tuple[Rate, ...]
    supply_charge: float = 0.0
    charges: tuple[Charge, ...] = ()
    demand: tuple[DemandCharge, ...] = ()
    gst: bool = False
    power_factor: float = 1.0

    @property
    def channels(self) -> set[str]:
        """Return the channels that have rates."""
        return {rate.channel for rate in self.rates}

    @property
    def has_fixed_costs(self) -> bool:
        """Return whether anything besides per-kWh rates is charged."""
        return bool(self.supply_charge or self.charges or self.demand)


def _time(item: Mapping[str, Any], key: str) -> int:
    return parse_minutes(str(item.get(key, "00:00")))


def parse_schedule(raw: Mapping[str, Any] | None) -> CostSchedule | None:
    """Return the schedule saved in the options, or None if there is none.

    A rate or charge that cannot be read is skipped rather than breaking the
    others.
    """
    if not raw:
        return None
    rates: list[Rate] = []
    for item in raw.get(CONF_RATES, []):
        try:
            limit = item.get(CONF_RATE_LIMIT)
            above = item.get(CONF_RATE_PRICE_ABOVE)
            rates.append(
                Rate(
                    channel=str(item[CONF_RATE_CHANNEL]),
                    name=str(item.get(CONF_RATE_NAME) or item[CONF_RATE_CHANNEL]),
                    price=float(item[CONF_RATE_PRICE]),
                    start=_time(item, CONF_RATE_START),
                    end=_time(item, CONF_RATE_END),
                    days=item.get(CONF_RATE_DAYS, RATE_DAYS_ALL),
                    limit=float(limit) if limit else None,
                    price_above=float(above) if limit and above is not None else None,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    charges: list[Charge] = []
    for item in raw.get(CONF_CHARGES, []):
        try:
            period = item.get(CONF_CHARGE_PERIOD, CHARGE_PERIOD_DAY)
            charges.append(
                Charge(
                    name=str(item.get(CONF_CHARGE_NAME) or "Charge"),
                    amount=float(item[CONF_CHARGE_AMOUNT]),
                    period=period if period in CHARGE_PERIODS else CHARGE_PERIOD_DAY,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    demand: list[DemandCharge] = []
    for item in raw.get(CONF_DEMAND, []):
        try:
            basis = item.get(CONF_DEMAND_BASIS, DEMAND_BASIS_MONTH)
            measure = item.get(CONF_DEMAND_MEASURE, DEMAND_MEASURE_HIGHEST)
            demand.append(
                DemandCharge(
                    name=str(item.get(CONF_RATE_NAME) or "Demand"),
                    price=float(item[CONF_DEMAND_PRICE]),
                    start=_time(item, CONF_RATE_START),
                    end=_time(item, CONF_RATE_END),
                    days=item.get(CONF_RATE_DAYS, RATE_DAYS_ALL),
                    basis=basis if basis in DEMAND_BASES else DEMAND_BASIS_MONTH,
                    months=tuple(
                        sorted({int(m) for m in item.get(CONF_DEMAND_MONTHS, [])})
                    ),
                    measure=measure
                    if measure in DEMAND_MEASURES
                    else DEMAND_MEASURE_HIGHEST,
                    minimum=float(item.get(CONF_DEMAND_MINIMUM) or 0.0),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    try:
        power_factor = float(raw.get(CONF_POWER_FACTOR) or 1.0)
    except (TypeError, ValueError):
        power_factor = 1.0
    schedule = CostSchedule(
        rates=tuple(rates),
        supply_charge=float(raw.get(CONF_SUPPLY_CHARGE) or 0.0),
        charges=tuple(charges),
        demand=tuple(demand),
        gst=bool(raw.get(CONF_GST)),
        power_factor=power_factor if 0 < power_factor <= 1 else 1.0,
    )
    if not rates and not schedule.has_fixed_costs:
        return None
    return schedule


class ScheduleImportError(ValueError):
    """The text to import is not a usable cost schedule."""


def _number(
    item: Mapping[str, Any], key: str, where: str, *, required: bool = False
) -> float | None:
    value = item.get(key)
    if value is None:
        if required:
            raise ScheduleImportError(f"{where} needs a number for {key!r}")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScheduleImportError(f"{where}: {key!r} must be a number, not {value!r}")
    return float(value)


def _choice(
    item: Mapping[str, Any],
    key: str,
    options: tuple[str, ...],
    default: str,
    where: str,
) -> str:
    value = item.get(key, default)
    if value not in options:
        raise ScheduleImportError(
            f"{where}: {key!r} must be one of {', '.join(options)}, not {value!r}"
        )
    return str(value)


def _clock_times(item: Mapping[str, Any], where: str) -> dict[str, str]:
    times = {}
    for key in (CONF_RATE_START, CONF_RATE_END):
        try:
            minutes = parse_minutes(str(item.get(key, "00:00")))
        except ValueError as err:
            raise ScheduleImportError(
                f"{where}: {key!r} must be a time like 16:00"
            ) from err
        times[key] = f"{minutes // 60 % 24:02d}:{minutes % 60:02d}:00"
    return times


def _demand_extras(item: Mapping[str, Any], where: str) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    months = item.get(CONF_DEMAND_MONTHS)
    if months is not None:
        if not isinstance(months, list) or not all(
            isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 12
            for m in months
        ):
            raise ScheduleImportError(
                f"{where}: 'months' must be a list of numbers from 1 to 12"
            )
        if months:
            extras[CONF_DEMAND_MONTHS] = sorted(set(months))
    if minimum := _number(item, CONF_DEMAND_MINIMUM, where):
        extras[CONF_DEMAND_MINIMUM] = minimum
    return extras


def _objects(raw: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    items = raw.get(key, [])
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ScheduleImportError(f"{key!r} must be a list of objects")
    return items


def _name(item: Mapping[str, Any], where: str) -> str:
    name = str(item.get(CONF_RATE_NAME) or "").strip()
    if not name:
        raise ScheduleImportError(f"{where} needs a name")
    return name


def import_schedule(
    text: str,
    channels: Mapping[str, str],
    nmi: str,
) -> dict[str, Any]:
    """Read a cost schedule file and return it in the form saved in the options.

    The file is JSON. Everything except each rate's ``name``, ``channel`` and
    ``price`` is optional::

        {"meter": "<nmi>", "supply_charge": 1.05, "gst": true,
         "power_factor": 0.95,
         "rates": [{"name": "Peak", "channel": "E1", "price": 30.5,
                    "start": "07:00", "end": "21:00", "days": "weekdays",
                    "limit": 5, "price_above": 2}],
         "charges": [{"name": "Metering", "amount": 3.45, "period": "day"}],
         "demand": [{"name": "Capacity", "price": 1.9, "start": "07:00",
                     "end": "21:00", "days": "weekdays", "basis": "month"}]}

    ``channels`` maps the meter's usable channels to their names.
    """
    try:
        raw = json.loads(text)
    except ValueError as err:
        raise ScheduleImportError(f"it is not valid JSON ({err})") from err
    if not isinstance(raw, dict):
        raise ScheduleImportError("it must be a JSON object")
    meter = raw.get("meter")
    if meter is not None and str(meter) != nmi:
        raise ScheduleImportError(
            f"it is for meter {meter}, but you are editing meter {nmi}"
        )

    rates: list[dict[str, Any]] = []
    for position, item in enumerate(_objects(raw, CONF_RATES), start=1):
        where = f"rate {position}"
        channel = str(item.get(CONF_RATE_CHANNEL, ""))
        if channel not in channels:
            known = ", ".join(f"{key} ({name})" for key, name in channels.items())
            raise ScheduleImportError(
                f"{where} uses channel {channel!r}; this meter has {known}"
            )
        rate: dict[str, Any] = {
            CONF_RATE_NAME: _name(item, where),
            CONF_RATE_CHANNEL: channel,
            CONF_RATE_PRICE: _number(item, CONF_RATE_PRICE, where, required=True),
            CONF_RATE_DAYS: _choice(
                item, CONF_RATE_DAYS, RATE_DAYS, RATE_DAYS_ALL, where
            ),
            **_clock_times(item, where),
        }
        if limit := _number(item, CONF_RATE_LIMIT, where):
            rate[CONF_RATE_LIMIT] = limit
            rate[CONF_RATE_PRICE_ABOVE] = _number(
                item, CONF_RATE_PRICE_ABOVE, where, required=True
            )
        rates.append(rate)

    charges = []
    for position, item in enumerate(_objects(raw, CONF_CHARGES), start=1):
        where = f"charge {position}"
        charges.append(
            {
                CONF_CHARGE_NAME: _name(item, where),
                CONF_CHARGE_AMOUNT: _number(
                    item, CONF_CHARGE_AMOUNT, where, required=True
                ),
                CONF_CHARGE_PERIOD: _choice(
                    item, CONF_CHARGE_PERIOD, CHARGE_PERIODS, CHARGE_PERIOD_DAY, where
                ),
            }
        )

    demand = []
    for position, item in enumerate(_objects(raw, CONF_DEMAND), start=1):
        where = f"demand charge {position}"
        demand.append(
            {
                CONF_RATE_NAME: _name(item, where),
                CONF_DEMAND_PRICE: _number(
                    item, CONF_DEMAND_PRICE, where, required=True
                ),
                CONF_RATE_DAYS: _choice(
                    item, CONF_RATE_DAYS, RATE_DAYS, RATE_DAYS_ALL, where
                ),
                CONF_DEMAND_BASIS: _choice(
                    item, CONF_DEMAND_BASIS, DEMAND_BASES, DEMAND_BASIS_MONTH, where
                ),
                CONF_DEMAND_MEASURE: _choice(
                    item,
                    CONF_DEMAND_MEASURE,
                    DEMAND_MEASURES,
                    DEMAND_MEASURE_HIGHEST,
                    where,
                ),
                **_demand_extras(item, where),
                **_clock_times(item, where),
            }
        )

    schedule: dict[str, Any] = {CONF_RATES: rates}
    if charges:
        schedule[CONF_CHARGES] = charges
    if demand:
        schedule[CONF_DEMAND] = demand
    if supply := _number(raw, CONF_SUPPLY_CHARGE, "the file"):
        schedule[CONF_SUPPLY_CHARGE] = supply
    if CONF_GST in raw:
        schedule[CONF_GST] = bool(raw[CONF_GST])
    if (factor := _number(raw, CONF_POWER_FACTOR, "the file")) is not None:
        if not 0 < factor <= 1:
            raise ScheduleImportError("'power_factor' must be above 0 and at most 1")
        schedule[CONF_POWER_FACTOR] = factor
    if not (rates or charges or demand or supply):
        raise ScheduleImportError("it has no rates or charges")
    return schedule


def schedule_signature(schedule: CostSchedule | None, extra: str = "") -> str:
    """Return a value that changes whenever the calculated costs would."""
    payload = json.dumps(
        [
            COST_VERSION,
            extra,
            schedule
            and [
                schedule.supply_charge,
                schedule.rates,
                schedule.charges,
                schedule.demand,
                schedule.gst,
                schedule.power_factor,
            ],
        ],
        default=lambda obj: [getattr(obj, name) for name in obj.__slots__],
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _weekly_table(rates: list[Rate]) -> list[int]:
    """Return the index of the rate in force each minute of the week (-1: none)."""
    table = [-1] * MINUTES_PER_WEEK
    minutes = [rate.weekly_minutes() for rate in rates]
    # Paint the broadest first so narrower rates overwrite it, and for equally
    # narrow rates the earlier one last so that it wins.
    for index in sorted(range(len(rates)), key=lambda i: (-len(minutes[i]), -i)):
        for minute in minutes[index]:
            table[minute] = index
    return table


def _window_flags(window: Rate) -> list[int]:
    """Return a flag for each minute of two weeks: 1 where ``window`` applies."""
    flags = [0] * (MINUTES_PER_WEEK * 2)
    for minute in window.weekly_minutes():
        flags[minute] = flags[minute + MINUTES_PER_WEEK] = 1
    return flags


def price_channel(
    schedule: CostSchedule,
    channel: str,
    energy: Mapping[datetime, float],
    tz: tzinfo,
) -> dict[datetime, float]:
    """Return the cost of each hour of a channel, in the currency's units.

    ``energy`` maps each UTC hour start to kWh. Hours with no matching rate
    cost nothing.
    """
    rates = [rate for rate in schedule.rates if rate.channel == channel]
    if not rates:
        return {}
    table = _weekly_table(rates) * 2  # Doubled so an hour never wraps the week.
    used = [0.0] * len(rates)
    current_day = None
    costs: dict[datetime, float] = {}
    for start in sorted(energy):
        day = start.astimezone(NEM_TIME).date()
        if day != current_day:
            current_day = day
            used = [0.0] * len(rates)
        local = start.astimezone(tz)
        first = local.weekday() * MINUTES_PER_DAY + local.hour * 60 + local.minute
        cents = 0.0
        for index, minutes in Counter(table[first : first + 60]).items():
            if index < 0:
                continue
            cents += _price_energy(
                rates[index], energy[start] * minutes / 60, used, index
            )
        costs[start] = round(cents / 100, PRECISION)
    return costs


def _price_energy(rate: Rate, kwh: float, used: list[float], index: int) -> float:
    """Return the cents for ``kwh`` at ``rate``, tracking the daily limit."""
    if rate.limit is None:
        return kwh * rate.price
    below = max(0.0, min(kwh, rate.limit - used[index]))
    used[index] += kwh
    above_price = rate.price if rate.price_above is None else rate.price_above
    return below * rate.price + (kwh - below) * above_price


def daily_fixed_cost(schedule: CostSchedule, day: date) -> float:
    """Return what the fixed charges come to on ``day``, before GST."""
    total = schedule.supply_charge
    for charge in schedule.charges:
        if charge.period == CHARGE_PERIOD_MONTH:
            total += charge.amount / calendar.monthrange(day.year, day.month)[1]
        else:
            total += charge.amount
    return total


def add_fixed_charges(
    costs: Mapping[datetime, float],
    hours: Iterable[datetime],
    schedule: CostSchedule,
) -> dict[datetime, float]:
    """Add each day's fixed charges, spread over its 24 hours, to ``costs``."""
    result = dict(costs)
    for hour in hours:
        per_hour = daily_fixed_cost(schedule, hour.astimezone(NEM_TIME).date()) / 24
        result[hour] = round(result.get(hour, 0.0) + per_hour, PRECISION)
    return result


def _month_index(day: date) -> int:
    return day.year * 12 + day.month - 1


HALF_HOUR = timedelta(minutes=30)


def half_hour_load(
    load: Mapping[datetime, float],
    half_hours: Mapping[datetime, float] | None = None,
) -> dict[datetime, float]:
    """Return the kWh in each half hour, from ``load`` and exact ``half_hours``.

    An hour of ``load`` with no exact half hours counts as two equal halves.
    """
    slots: dict[datetime, float] = {}
    for hour, kwh in load.items():
        slots[hour] = slots[hour + HALF_HOUR] = kwh / 2
    slots.update(half_hours or {})
    return slots


def _highest_demands(
    charge: DemandCharge,
    slots: Mapping[datetime, float],
    tz: tzinfo,
) -> dict[int, float]:
    """Return each month's highest demand in kW for one charge."""
    flags = _window_flags(charge.window())
    daily: dict[date, list[float]] = {}
    for slot, kwh in slots.items():
        day = slot.astimezone(NEM_TIME).date()
        if charge.months and day.month not in charge.months:
            continue
        local = slot.astimezone(tz)
        first = local.weekday() * MINUTES_PER_DAY + local.hour * 60 + local.minute
        if sum(flags[first : first + 30]) >= 15:
            daily.setdefault(day, []).append(kwh * 2)  # kWh in 30 minutes -> kW
    peaks: dict[int, float] = {}
    for day, values in daily.items():
        value = (
            sum(values) / len(values)
            if charge.measure == DEMAND_MEASURE_AVERAGE
            else max(values)
        )
        month = _month_index(day)
        peaks[month] = max(peaks.get(month, 0.0), value)
    return peaks


def demand_costs(
    schedule: CostSchedule,
    load: Mapping[datetime, float],
    tz: tzinfo,
    half_hours: Mapping[datetime, float] | None = None,
) -> dict[datetime, float]:
    """Return the hourly share of each month's demand charges.

    ``load`` is the energy in each hour, in kWh, and ``half_hours`` the exact
    energy in each half hour where it is known. A charge's demand for a month
    is its highest half hour (or, for a daily average, the highest of each
    day's average) inside the charge's times and months, divided by the power
    factor to estimate kVA. A yearly charge uses the highest of the last twelve
    months. The month's charge is spread evenly over its hours, which are
    grouped into months by NEM date.
    """
    if not schedule.demand or not load:
        return {}
    months: dict[int, list[datetime]] = {}
    for hour in sorted(load):
        months.setdefault(_month_index(hour.astimezone(NEM_TIME).date()), []).append(
            hour
        )
    slots = half_hour_load(load, half_hours)
    result: dict[datetime, float] = {}
    for charge in schedule.demand:
        peaks = _highest_demands(charge, slots, tz)
        for month, hours in months.items():
            if charge.basis == DEMAND_BASIS_YEAR:
                peak = max(
                    (v for m, v in peaks.items() if 0 <= month - m <= 11), default=0.0
                )
            else:
                peak = peaks.get(month, 0.0)
            if not charge.months or peak or charge.basis == DEMAND_BASIS_YEAR:
                peak = max(peak, charge.minimum)
            share = peak / schedule.power_factor * charge.price / len(hours)
            for hour in hours:
                result[hour] = result.get(hour, 0.0) + share
    return {hour: round(value, PRECISION) for hour, value in result.items()}


def add_costs(
    first: Mapping[datetime, float], second: Mapping[datetime, float]
) -> dict[datetime, float]:
    """Return the hour-by-hour sum of two sets of costs."""
    result = dict(first)
    for hour, value in second.items():
        result[hour] = round(result.get(hour, 0.0) + value, PRECISION)
    return result


def apply_gst(costs: Mapping[datetime, float]) -> dict[datetime, float]:
    """Return ``costs`` with GST added."""
    return {
        hour: round(value * (1 + GST_RATE), PRECISION) for hour, value in costs.items()
    }
