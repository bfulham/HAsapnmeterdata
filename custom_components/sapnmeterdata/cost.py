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

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

from .const import (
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
    RATE_DAYS_ALL,
    RATE_DAYS_WEEKDAYS,
    RATE_DAYS_WEEKENDS,
)
from .series import NEM_TIME, PRECISION

MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
# Changing how costs are calculated rebuilds every saved cost statistic.
COST_VERSION = 1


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
class CostSchedule:
    """The rates and supply charge for one meter."""

    rates: tuple[Rate, ...]
    supply_charge: float = 0.0

    @property
    def channels(self) -> set[str]:
        """Return the channels that have rates."""
        return {rate.channel for rate in self.rates}


def parse_schedule(raw: Mapping[str, Any] | None) -> CostSchedule | None:
    """Return the schedule saved in the options, or None if there is none.

    A rate that cannot be read is skipped rather than breaking the others.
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
                    start=parse_minutes(item.get(CONF_RATE_START, "00:00")),
                    end=parse_minutes(item.get(CONF_RATE_END, "00:00")),
                    days=item.get(CONF_RATE_DAYS, RATE_DAYS_ALL),
                    limit=float(limit) if limit else None,
                    price_above=float(above) if limit and above is not None else None,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    supply = float(raw.get(CONF_SUPPLY_CHARGE) or 0.0)
    if not rates and not supply:
        return None
    return CostSchedule(rates=tuple(rates), supply_charge=supply)


def schedule_signature(schedule: CostSchedule | None, extra: str = "") -> str:
    """Return a value that changes whenever the calculated costs would."""
    payload = json.dumps(
        [COST_VERSION, extra, schedule and [schedule.supply_charge, schedule.rates]],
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


def add_supply_charge(
    costs: dict[datetime, float],
    hours: Iterable[datetime],
    supply_charge: float,
) -> dict[datetime, float]:
    """Add a day's supply charge, spread over the 24 hours, to ``costs``."""
    per_hour = supply_charge / 24
    result = dict(costs)
    for hour in hours:
        result[hour] = round(result.get(hour, 0.0) + per_hour, PRECISION)
    return result
