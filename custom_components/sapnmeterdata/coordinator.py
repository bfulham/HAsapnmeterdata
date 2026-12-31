"""Keep SA Power Networks meter data in Home Assistant statistics.

Each sync signs in once and, for every selected meter:

- imports the complete history of any enabled channel this config entry has
  not imported before (replacing whatever that statistic held); otherwise
- requests every day from the oldest day still needed to the newest day SAPN
  should have published, and merges it into the statistics.

A day that is missing, or whose readings are not yet final, is recorded as
pending and re-requested on later syncs for up to ``PENDING_RETENTION_DAYS``.
Missing days never stop newer days from being imported.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

import aiohttp
from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .channels import channel_settings, enabled_channels
from .const import (
    CHANNEL_CONSUMPTION,
    CHANNEL_RETURN,
    CONF_CHANNELS,
    CONF_COST_SCHEDULES,
    CONF_METER_NAMES,
    CONF_NMIS,
    CONNECTION_RETRY_SECONDS,
    DISCOVERY_DAYS,
    DOMAIN,
    HISTORY_CHUNK_DAYS,
    HISTORY_EMPTY_DAYS,
    HISTORY_MAX_DAYS,
    ISSUE_PASSWORD_CHANGE,
    LOGGER,
    LOGIN_FAILURES_BEFORE_REAUTH,
    PENDING_RETENTION_DAYS,
    PORTAL_LOGIN_URL,
    REQUEST_DELAY_SECONDS,
    STATUS_ERROR,
    STATUS_SYNCING,
    STATUS_UP_TO_DATE,
    STATUS_WAITING,
    STORE_VERSION,
)
from .cost import (
    HALF_HOUR,
    CostSchedule,
    add_costs,
    add_fixed_charges,
    apply_gst,
    demand_costs,
    parse_schedule,
    price_channel,
    schedule_signature,
)
from .portal import (
    NEM12Error,
    SAPNAuthError,
    SAPNClient,
    SAPNConnectionError,
    SAPNError,
    SAPNLoginFailedError,
    SAPNNoDataError,
    SAPNPasswordChangeRequiredError,
    SAPNPortalError,
)
from .series import DaySummary, day_start_utc, merge_points, summarize_nem12
from .statistics import (
    async_hourly_states,
    async_merge_statistics,
    async_replace_statistics,
    cost_metadata,
    cost_statistic_id,
    statistic_id,
    statistic_metadata,
)
from .timing import (
    latest_published_day,
    next_sync_after_error,
    next_sync_after_success,
)

type SAPNConfigEntry = ConfigEntry[SAPNCoordinator]
type ChannelDays = dict[str, dict[date, DaySummary]]

ONE_DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class MeterStatus:
    """What is known about one meter after the latest sync."""

    name: str
    latest_day: date | None = None
    pending_days: int = 0
    waiting: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SyncStatus:
    """The coordinator's data: the outcome of the latest sync."""

    state: str
    meters: dict[str, MeterStatus]
    last_success: datetime | None = None
    next_sync: datetime | None = None
    error: str | None = None


@dataclass(slots=True)
class Stream:
    """Import progress for one meter channel (one external statistic)."""

    nmi: str
    channel: str
    first: date | None = None
    last: date | None = None
    pending: set[date] = field(default_factory=set)

    def next_day(self, latest: date) -> date:
        """Return the oldest day this channel still needs."""
        if self.last is None:
            needed = latest - timedelta(days=DISCOVERY_DAYS - 1)
        else:
            needed = self.last + ONE_DAY
        return min([needed, *self.pending])

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "nmi": self.nmi,
            "channel": self.channel,
            "first": self.first.isoformat() if self.first else None,
            "last": self.last.isoformat() if self.last else None,
            "pending": sorted(day.isoformat() for day in self.pending),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Stream:
        """Restore a stream saved by ``as_dict``."""
        return cls(
            nmi=raw["nmi"],
            channel=raw["channel"],
            first=date.fromisoformat(raw["first"]) if raw.get("first") else None,
            last=date.fromisoformat(raw["last"]) if raw.get("last") else None,
            pending={date.fromisoformat(day) for day in raw.get("pending", [])},
        )


@contextmanager
def portal_session(hass: HomeAssistant) -> Iterator[aiohttp.ClientSession]:
    """Yield a client session with its own cookie jar for one portal login."""
    session = async_create_clientsession(hass, auto_cleanup=False)
    try:
        yield session
    finally:
        # Sessions from Home Assistant share its connector, so they are
        # detached rather than closed.
        session.detach()


def _merge_days(target: ChannelDays, source: ChannelDays) -> ChannelDays:
    for channel, days in source.items():
        target.setdefault(channel, {}).update(days)
    return target


def _newest_day(data: ChannelDays) -> date | None:
    return max((day for days in data.values() for day in days), default=None)


def _price_channels(
    schedule: CostSchedule,
    energy: Mapping[str, Mapping[datetime, float]],
    fixed_channel: str | None,
    returns: set[str],
    tz: tzinfo,
    half_hours: Mapping[datetime, float],
) -> dict[str, dict[datetime, float]]:
    """Return each channel's hourly costs.

    The fixed and demand charges are added to ``fixed_channel``, and GST to
    every channel except the ``returns`` (feed-in credits carry none).
    """
    costs: dict[str, dict[datetime, float]] = {}
    for channel, hours in energy.items():
        priced = price_channel(schedule, channel, hours, tz)
        if channel == fixed_channel:
            priced = add_fixed_charges(priced, hours, schedule)
            priced = add_costs(priced, demand_costs(schedule, hours, tz, half_hours))
        if schedule.gst and channel not in returns:
            priced = apply_gst(priced)
        costs[channel] = priced
    return costs


class SAPNCoordinator(DataUpdateCoordinator[SyncStatus]):
    """Sync SAPN meter data into long-term statistics on a schedule."""

    config_entry: SAPNConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SAPNConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            # Set after every sync from SAPN's publication schedule.
            update_interval=None,
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._streams: dict[str, Stream] = {}
        # Per meter: the cost schedule last applied and the statistics it wrote.
        self._costs: dict[str, dict[str, Any]] = {}
        # Per meter and channel: kWh in each half hour of each day, kept so that
        # demand charges can be worked out exactly. Only kept for meters whose
        # cost schedule has a demand charge.
        self._half_hours: dict[str, dict[str, dict[str, list[float | None]]]] = {}
        self._lock = asyncio.Lock()
        self._failures = 0
        self._login_failures = 0
        self._last_success: datetime | None = None
        self._meter_errors: dict[str, str] = {}
        self._waiting: set[str] = set()
        self._next_request = 0.0

    @property
    def nmis(self) -> list[str]:
        """Return the selected meters."""
        return list(self.config_entry.options.get(CONF_NMIS, []))

    def meter_name(self, nmi: str) -> str:
        """Return a meter's display name."""
        return self.config_entry.options.get(CONF_METER_NAMES, {}).get(nmi) or nmi

    async def async_load(self) -> None:
        """Restore saved progress and publish an initial status."""
        stored = await self._store.async_load() or {}
        self._streams = {
            stat_id: Stream.from_dict(raw)
            for stat_id, raw in stored.get("streams", {}).items()
        }
        self._costs = stored.get("costs", {})
        self._half_hours = stored.get("half_hours", {})
        if last_success := stored.get("last_success"):
            self._last_success = dt_util.parse_datetime(last_success)
        self.data = self._status(STATUS_SYNCING)

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "streams": {
                    stat_id: stream.as_dict()
                    for stat_id, stream in self._streams.items()
                },
                "last_success": (
                    self._last_success.isoformat() if self._last_success else None
                ),
                "costs": self._costs,
                "half_hours": self._half_hours,
            }
        )

    @callback
    def async_start(self, _hass: HomeAssistant | None = None) -> None:
        """Run the first sync in the background once Home Assistant is up."""
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), f"{DOMAIN} sync"
        )

    def stream_diagnostics(self) -> dict[str, dict[str, Any]]:
        """Return import progress for diagnostics."""
        return {stat_id: stream.as_dict() for stat_id, stream in self._streams.items()}

    def _known_channels(self, nmi: str) -> set[str]:
        return {
            stream.channel for stream in self._streams.values() if stream.nmi == nmi
        }

    def _status(
        self,
        state: str,
        next_sync: datetime | None = None,
        error: str | None = None,
    ) -> SyncStatus:
        meters: dict[str, MeterStatus] = {}
        for nmi in self.nmis:
            channels = enabled_channels(
                self.config_entry.options, nmi, self._known_channels(nmi)
            )
            streams = [
                self._streams[stat_id]
                for channel in channels
                if (stat_id := statistic_id(nmi, channel)) in self._streams
            ]
            lasts = [stream.last for stream in streams if stream.last]
            pending: set[date] = set().union(*(stream.pending for stream in streams))
            meters[nmi] = MeterStatus(
                name=self.meter_name(nmi),
                latest_day=min(lasts) if lasts else None,
                pending_days=len(pending),
                waiting=nmi in self._waiting,
                error=self._meter_errors.get(nmi),
            )
        return SyncStatus(
            state=state,
            meters=meters,
            last_success=self._last_success,
            next_sync=next_sync,
            error=error,
        )

    def _schedule(self, next_sync: datetime) -> None:
        self.update_interval = max(next_sync - dt_util.utcnow(), timedelta(minutes=1))

    async def _async_update_data(self) -> SyncStatus:
        """Run one sync and decide when the next one should happen."""
        async with self._lock:
            if self.data is not None:
                self.data = replace(self.data, state=STATUS_SYNCING)
                self.async_update_listeners()
            await self._async_reconcile_costs()
            try:
                waiting = await self._async_sync()
            except SAPNPasswordChangeRequiredError as err:
                self._async_report_password_change()
                return self._failed(err)
            except SAPNAuthError as err:
                self._async_clear_password_change()
                raise ConfigEntryAuthFailed(f"SAPN rejected the login: {err}") from err
            except SAPNLoginFailedError as err:
                self._login_failures += 1
                if self._login_failures >= LOGIN_FAILURES_BEFORE_REAUTH:
                    raise ConfigEntryAuthFailed(
                        f"Signing in to SAPN failed {self._login_failures} times "
                        f"in a row: {err}"
                    ) from err
                return self._failed(err)
            except SAPNError as err:
                return self._failed(err)
            except Exception as err:
                LOGGER.exception("Unexpected error while syncing SAPN meter data")
                return self._failed(err)

            self._login_failures = 0
            self._async_clear_password_change()
            if self._meter_errors:
                return self._failed(
                    "; ".join(
                        f"{self.meter_name(nmi)}: {message}"
                        for nmi, message in self._meter_errors.items()
                    )
                )
            if self._failures:
                LOGGER.info("SAPN meter data sync is working again")
            self._failures = 0
            self._last_success = dt_util.utcnow()
            await self._async_save()
            next_sync = next_sync_after_success(dt_util.utcnow(), waiting)
            self._schedule(next_sync)
            return self._status(
                STATUS_WAITING if waiting else STATUS_UP_TO_DATE, next_sync
            )

    @property
    def _password_change_issue_id(self) -> str:
        return f"{ISSUE_PASSWORD_CHANGE}_{self.config_entry.entry_id}"

    @callback
    def _async_report_password_change(self) -> None:
        """Tell the user that SAPN wants a new password."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._password_change_issue_id,
            is_fixable=True,
            data={"entry_id": self.config_entry.entry_id},
            severity=ir.IssueSeverity.ERROR,
            learn_more_url=PORTAL_LOGIN_URL,
            translation_key=ISSUE_PASSWORD_CHANGE,
            translation_placeholders={"email": self.config_entry.data[CONF_EMAIL]},
        )

    @callback
    def _async_clear_password_change(self) -> None:
        """Remove the new-password issue once sign-in no longer asks for one."""
        ir.async_delete_issue(self.hass, DOMAIN, self._password_change_issue_id)

    def _failed(self, err: Exception | str) -> SyncStatus:
        self._failures += 1
        next_sync = next_sync_after_error(dt_util.utcnow(), self._failures)
        log = LOGGER.warning if self._failures == 1 else LOGGER.debug
        log("SAPN meter data sync failed, retrying at %s: %s", next_sync, err)
        self._schedule(next_sync)
        return self._status(STATUS_ERROR, next_sync, str(err))

    async def _async_sync(self) -> bool:
        """Sync every selected meter; return whether SAPN is behind schedule."""
        latest = latest_published_day(dt_util.utcnow())
        with portal_session(self.hass) as session:
            client = SAPNClient(
                session,
                self.config_entry.data[CONF_EMAIL],
                self.config_entry.data[CONF_PASSWORD],
            )
            await client.login()
            self._waiting.clear()
            self._meter_errors = {
                nmi: message
                for nmi, message in self._meter_errors.items()
                if nmi in self.nmis
            }
            for nmi in self.nmis:
                try:
                    if await self._async_sync_meter(client, nmi, latest):
                        self._waiting.add(nmi)
                except (SAPNAuthError, SAPNLoginFailedError, SAPNConnectionError):
                    raise
                except SAPNError as err:
                    LOGGER.debug("Sync of SAPN meter %s failed: %s", nmi, err)
                    self._meter_errors[nmi] = str(err)
                else:
                    self._meter_errors.pop(nmi, None)
                finally:
                    await self._async_save()
        return bool(self._waiting)

    async def _async_sync_meter(
        self,
        client: SAPNClient,
        nmi: str,
        latest: date,
    ) -> bool:
        """Sync one meter; return whether its newest published day is missing."""
        options = self.config_entry.options
        known = self._known_channels(nmi)
        enabled = enabled_channels(options, nmi, known)
        if not enabled and (known or options.get(CONF_CHANNELS, {}).get(nmi)):
            return False  # Every channel of this meter is set to Ignore.
        imported = {
            channel: self._streams[stat_id]
            for channel in enabled
            if (stat_id := statistic_id(nmi, channel)) in self._streams
        }

        if enabled and len(imported) == len(enabled):
            start = min(stream.next_day(latest) for stream in imported.values())
            data: ChannelDays = {}
            if start <= latest:
                data = await self._async_fetch_range(client, nmi, start, latest)
            enabled = enabled_channels(options, nmi, known | set(data))
            new_channels = [channel for channel in enabled if channel not in imported]
            history = (
                await self._async_fetch_history(client, nmi, latest)
                if new_channels
                else {}
            )
        else:
            # Some enabled channel has never been imported, or the meter's
            # channels are not known yet: request the meter's full history.
            data = history = await self._async_fetch_history(client, nmi, latest)
            enabled = enabled_channels(options, nmi, known | set(history))

        newest = _newest_day(data)
        rebuild_costs = await self._async_collect_half_hours(
            client, nmi, latest, data, history
        )
        for channel, name in enabled.items():
            stat_id = statistic_id(nmi, channel)
            if stream := self._streams.get(stat_id):
                await self._async_apply(
                    stream, name, data.get(channel, {}), newest, latest
                )
            else:
                await self._async_import_history(
                    nmi, channel, name, history.get(channel, {}), latest
                )
                rebuild_costs = True

        changed = {day for days in (*data.values(), *history.values()) for day in days}
        await self._async_update_costs(nmi, changed, rebuild_costs)

        lasts = [
            stream.last
            for channel in enabled
            if (stream := self._streams.get(statistic_id(nmi, channel))) and stream.last
        ]
        return bool(lasts) and max(lasts) < latest

    async def _async_reconcile_costs(self) -> None:
        """Apply cost schedules that changed since costs were last calculated."""
        for nmi in {*self.nmis, *self._costs}:
            try:
                await self._async_update_costs(nmi, set())
            except Exception:
                LOGGER.exception("Could not update SAPN costs for %s", nmi)
        await self._async_save()

    def _schedule_for(self, nmi: str) -> CostSchedule | None:
        """Return the meter's cost schedule, if it has one."""
        return parse_schedule(
            self.config_entry.options.get(CONF_COST_SCHEDULES, {}).get(nmi)
            if nmi in self.nmis
            else None
        )

    async def _async_collect_half_hours(
        self,
        client: SAPNClient,
        nmi: str,
        latest: date,
        data: ChannelDays,
        history: ChannelDays,
    ) -> bool:
        """Keep the half-hour readings that demand charges need.

        Returns whether costs must be rebuilt because earlier days were added.
        """
        schedule = self._schedule_for(nmi)
        channel = self._cost_channels(nmi, schedule)[1] if schedule else None
        if schedule is None or not schedule.demand or channel is None:
            self._half_hours.pop(nmi, None)
            return False
        kept = self._half_hours.setdefault(nmi, {})
        rebuilt = False
        if not kept.get(channel):
            # Demand charges were added after this meter's history was
            # imported, so fetch it again for its half-hour readings.
            history = history or await self._async_fetch_history(client, nmi, latest)
            rebuilt = True
        for days_by_channel in (data, history):
            for name, days in days_by_channel.items():
                store = kept.setdefault(name, {})
                for day, summary in days.items():
                    if summary.half_hours:
                        store[day.isoformat()] = list(summary.half_hours)
        return rebuilt

    def _stored_half_hours(self, nmi: str, channel: str) -> dict[datetime, float]:
        """Return the kept half-hour readings as UTC start -> kWh."""
        readings: dict[datetime, float] = {}
        for day, values in self._half_hours.get(nmi, {}).get(channel, {}).items():
            start = day_start_utc(date.fromisoformat(day))
            for index, value in enumerate(values):
                if value is not None:
                    readings[start + index * HALF_HOUR] = value
        return readings

    def _cost_channels(
        self, nmi: str, schedule: CostSchedule
    ) -> tuple[dict[str, tuple[str, str]], str | None]:
        """Return ``{channel: (kind, name)}`` to price, and the supply charge's.

        The fixed and demand charges are added to the first consumption channel.
        """
        options = self.config_entry.options
        enabled = enabled_channels(options, nmi, self._known_channels(nmi))
        primary = next(
            (
                channel
                for channel in enabled
                if channel_settings(options, nmi, channel)[1] == CHANNEL_CONSUMPTION
            ),
            None,
        )
        wanted = schedule.channels & set(enabled)
        if schedule.has_fixed_costs and primary:
            wanted.add(primary)
        channels = {}
        for channel in sorted(wanted):
            is_return = channel_settings(options, nmi, channel)[1] == CHANNEL_RETURN
            kind = "compensation" if is_return else "cost"
            channels[channel] = (
                kind,
                f"{self._statistic_name(nmi, enabled[channel])} {kind}",
            )
        return channels, primary if schedule.has_fixed_costs else None

    async def _async_update_costs(
        self, nmi: str, changed: set[date], rebuild: bool = False
    ) -> None:
        """Write a meter's cost statistics from its imported energy.

        Costs are rebuilt from the start when the schedule has changed (or
        ``rebuild`` is set); otherwise only the ``changed`` days are repriced.
        """
        saved = self._costs.get(nmi, {})
        schedule = self._schedule_for(nmi)
        channels, supply_channel = (
            self._cost_channels(nmi, schedule) if schedule else ({}, None)
        )
        stat_ids = {
            channel: cost_statistic_id(nmi, channel, kind)
            for channel, (kind, _) in channels.items()
        }
        stale = set(saved.get("stats", [])) - set(stat_ids.values())
        if stale:
            recorder = get_instance(self.hass)
            recorder.async_clear_statistics(sorted(stale))
            await recorder.async_block_till_done()
        if not channels or schedule is None:
            self._costs.pop(nmi, None)
            return

        currency = self.hass.config.currency
        tz = dt_util.get_default_time_zone()
        signature = schedule_signature(
            schedule,
            f"{currency}|{tz}|{sorted((c, k) for c, (k, _) in channels.items())}"
            f"|{supply_channel}",
        )
        # A month's demand charge depends on every hour in it, so those costs
        # are always rebuilt in full.
        full = rebuild or bool(schedule.demand) or saved.get("signature") != signature
        streams = {
            channel: stream
            for channel in channels
            if (stream := self._streams.get(statistic_id(nmi, channel)))
            and stream.first
            and stream.last
        }
        if not streams:
            return  # Nothing imported yet; costs follow once there is energy.
        first = min(stream.first for stream in streams.values() if stream.first)
        last = max(stream.last for stream in streams.values() if stream.last)
        if full:
            days = (first, last)
        else:
            in_range = [day for day in changed if first <= day <= last]
            if not in_range:
                self._costs[nmi] = {
                    "signature": signature,
                    "stats": sorted(stat_ids.values()),
                }
                return
            days = (min(in_range), max(in_range))

        start, end = day_start_utc(days[0]), day_start_utc(days[1]) + ONE_DAY
        energy = {
            channel: await async_hourly_states(
                self.hass, statistic_id(nmi, channel), start, end
            )
            for channel in streams
        }
        returns = {
            channel for channel, (kind, _) in channels.items() if kind == "compensation"
        }
        costs = await self.hass.async_add_executor_job(
            _price_channels,
            schedule,
            energy,
            supply_channel,
            returns,
            tz,
            self._stored_half_hours(nmi, supply_channel) if supply_channel else {},
        )
        for channel, points in costs.items():
            metadata = cost_metadata(stat_ids[channel], channels[channel][1], currency)
            if full:
                await async_replace_statistics(self.hass, metadata, points)
            else:
                await async_merge_statistics(
                    self.hass, metadata, points, day_start_utc(first)
                )
        self._costs[nmi] = {
            "signature": signature,
            "stats": sorted(stat_ids.values()),
        }
        LOGGER.info(
            "Updated SAPN costs for %s from %s to %s%s",
            nmi,
            days[0],
            days[1],
            " (rebuilt)" if full else "",
        )

    def _statistic_name(self, nmi: str, channel_name: str) -> str:
        return f"SAPN {self.meter_name(nmi)} {channel_name}"

    async def _async_import_history(
        self,
        nmi: str,
        channel: str,
        name: str,
        days: Mapping[date, DaySummary],
        latest: date,
    ) -> None:
        """Replace a statistic with a channel's complete history."""
        stat_id = statistic_id(nmi, channel)
        stream = Stream(nmi=nmi, channel=channel)
        points = merge_points(days.values())
        if points:
            await async_replace_statistics(
                self.hass,
                statistic_metadata(stat_id, self._statistic_name(nmi, name)),
                points,
            )
            stream.first, stream.last = min(days), max(days)
            stream.pending = {day for day, summary in days.items() if not summary.final}
            horizon = latest - timedelta(days=PENDING_RETENTION_DAYS)
            stream.pending.update(
                self._missing_days(days, max(stream.first, horizon), stream.last)
            )
            self._prune_pending(stream, latest)
            LOGGER.info(
                "Imported SAPN history for %s %s from %s to %s",
                nmi,
                channel,
                stream.first,
                stream.last,
            )
        else:
            # Statistics left under this ID by an earlier installation would
            # otherwise be continued as if this entry had written them.
            recorder = get_instance(self.hass)
            recorder.async_clear_statistics([stat_id])
            await recorder.async_block_till_done()
            LOGGER.info("SAPN has no history for %s %s yet", nmi, channel)
        self._streams[stat_id] = stream

    async def _async_apply(
        self,
        stream: Stream,
        name: str,
        days: Mapping[date, DaySummary],
        newest: date | None,
        latest: date,
    ) -> None:
        """Merge newly downloaded days into an imported channel."""
        start = stream.next_day(latest)
        points: dict[datetime, float] = {}
        for day, summary in days.items():
            if day < start and day not in stream.pending:
                continue
            points.update(summary.points())
            if summary.final:
                stream.pending.discard(day)
            else:
                stream.pending.add(day)
        if days:
            stream.first = min([*days, *([stream.first] if stream.first else [])])
            stream.last = max([*days, *([stream.last] if stream.last else [])])
        if stream.first is not None and newest is not None:
            # Other channels of this meter have data through ``newest``, so a
            # day this channel lacks before then is a gap to retry later.
            stream.pending.update(
                self._missing_days(days, max(start, stream.first), newest)
            )
        self._prune_pending(stream, latest)
        if points:
            assert stream.first is not None
            await async_merge_statistics(
                self.hass,
                statistic_metadata(
                    statistic_id(stream.nmi, stream.channel),
                    self._statistic_name(stream.nmi, name),
                ),
                points,
                day_start_utc(stream.first),
            )

    @staticmethod
    def _missing_days(present: Iterable[date], start: date, through: date) -> set[date]:
        """Return the days from ``start`` to ``through`` that are not present."""
        days = {start + timedelta(days=n) for n in range((through - start).days + 1)}
        return days - set(present)

    @staticmethod
    def _prune_pending(stream: Stream, latest: date) -> None:
        horizon = latest - timedelta(days=PENDING_RETENTION_DAYS)
        stream.pending = {
            day
            for day in stream.pending
            if day >= horizon and (stream.first is None or day >= stream.first)
        }

    async def _async_pace(self) -> None:
        """Keep a gap between portal requests."""
        delay = self._next_request - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._next_request = time.monotonic() + REQUEST_DELAY_SECONDS

    async def _async_download(
        self,
        client: SAPNClient,
        nmi: str,
        first_day: date,
        last_day: date,
    ) -> ChannelDays:
        """Download and summarize a date range, splitting it if SAPN refuses."""
        try:
            text = await self._async_request(client, nmi, first_day, last_day)
            if text is None:
                return {}
            return await self.hass.async_add_executor_job(
                summarize_nem12, text, nmi, first_day, last_day
            )
        except SAPNLoginFailedError:
            raise
        except (SAPNPortalError, NEM12Error) as err:
            if first_day >= last_day:
                raise SAPNPortalError(
                    f"SAPN data for {nmi} on {first_day} could not be read: {err}"
                ) from err
            LOGGER.debug(
                "Splitting SAPN request for %s %s to %s after: %s",
                nmi,
                first_day,
                last_day,
                err,
            )
        middle = first_day + (last_day - first_day) // 2
        older = await self._async_download(client, nmi, first_day, middle)
        newer = await self._async_download(client, nmi, middle + ONE_DAY, last_day)
        return _merge_days(older, newer)

    async def _async_request(
        self,
        client: SAPNClient,
        nmi: str,
        first_day: date,
        last_day: date,
    ) -> str | None:
        """Request NEM12 text, retrying once after a connection problem."""
        for attempt in range(2):
            await self._async_pace()
            try:
                return await client.download_nem12(nmi, first_day, last_day)
            except SAPNNoDataError:
                return None
            except SAPNConnectionError as err:
                if attempt:
                    raise
                LOGGER.debug("Retrying SAPN request for %s after: %s", nmi, err)
                await asyncio.sleep(CONNECTION_RETRY_SECONDS)
        raise AssertionError("unreachable")

    async def _async_fetch_range(
        self,
        client: SAPNClient,
        nmi: str,
        first_day: date,
        last_day: date,
    ) -> ChannelDays:
        """Download a date range in chunks, oldest first."""
        data: ChannelDays = {}
        chunk_start = first_day
        while chunk_start <= last_day:
            chunk_end = min(
                last_day, chunk_start + timedelta(days=HISTORY_CHUNK_DAYS - 1)
            )
            _merge_days(
                data,
                await self._async_download(client, nmi, chunk_start, chunk_end),
            )
            chunk_start = chunk_end + ONE_DAY
        return data

    async def _async_fetch_history(
        self,
        client: SAPNClient,
        nmi: str,
        latest: date,
    ) -> ChannelDays:
        """Download a meter's history, newest first, until it runs out."""
        data: ChannelDays = {}
        earliest = latest - timedelta(days=HISTORY_MAX_DAYS - 1)
        end = latest
        empty_days = 0
        error: SAPNPortalError | None = None
        while end >= earliest and empty_days < HISTORY_EMPTY_DAYS:
            start = max(earliest, end - timedelta(days=HISTORY_CHUNK_DAYS - 1))
            try:
                chunk = await self._async_download(client, nmi, start, end)
            except SAPNLoginFailedError:
                raise
            except SAPNPortalError as err:
                LOGGER.debug("Skipping SAPN history %s to %s: %s", start, end, err)
                error, chunk = err, {}
            if any(chunk.values()):
                _merge_days(data, chunk)
                empty_days = 0
            else:
                empty_days += (end - start).days + 1
            end = start - ONE_DAY
        if not data and error is not None:
            raise error
        return data
