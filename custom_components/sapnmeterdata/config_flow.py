"""Config flow for SA Power Networks Meter Data."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)
from homeassistant.util import dt as dt_util

from .channels import channel_settings
from .const import (
    CHANNEL_IGNORE,
    CHANNEL_TYPES,
    CHARGE_PERIOD_DAY,
    CHARGE_PERIODS,
    CONF_CHANNEL_NAME,
    CONF_CHANNEL_TYPE,
    CONF_CHANNELS,
    CONF_CHARGE_AMOUNT,
    CONF_CHARGE_NAME,
    CONF_CHARGE_PERIOD,
    CONF_CHARGES,
    CONF_COST_SCHEDULES,
    CONF_DEMAND,
    CONF_DEMAND_BASIS,
    CONF_DEMAND_MEASURE,
    CONF_DEMAND_MINIMUM,
    CONF_DEMAND_MONTHS,
    CONF_DEMAND_PRICE,
    CONF_GST,
    CONF_METER_NAMES,
    CONF_NMIS,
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
    DEMAND_MEASURE_HIGHEST,
    DEMAND_MEASURES,
    DISCOVERY_DAYS,
    DOMAIN,
    LOGGER,
    RATE_DAYS,
    RATE_DAYS_ALL,
)
from .coordinator import SAPNConfigEntry, portal_session
from .cost import ScheduleImportError, import_schedule, parse_minutes
from .portal import (
    MeterAssignment,
    NEM12Error,
    SAPNAuthError,
    SAPNClient,
    SAPNConnectionError,
    SAPNLoginFailedError,
    SAPNNoDataError,
    SAPNPasswordChangeRequiredError,
    SAPNPortalError,
)
from .series import summarize_nem12
from .timing import latest_published_day

EMAIL_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
)
PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): EMAIL_SELECTOR,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)
REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR})
CHANNEL_TYPE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(CHANNEL_TYPES),
        translation_key="channel_type",
        mode=SelectSelectorMode.DROPDOWN,
    )
)


def _error_key(err: Exception) -> str:
    """Map a portal error to a form error key."""
    if isinstance(err, (SAPNAuthError, SAPNLoginFailedError)):
        return "invalid_auth"
    if isinstance(err, SAPNPasswordChangeRequiredError):
        return "password_change_required"
    if isinstance(err, SAPNConnectionError):
        return "cannot_connect"
    if isinstance(err, SAPNPortalError):
        return "portal_error"
    LOGGER.exception("Unexpected error talking to the SAPN portal")
    return "unknown"


async def _async_fetch_meters(
    hass: HomeAssistant,
    email: str,
    password: str,
) -> list[MeterAssignment]:
    with portal_session(hass) as session:
        client = SAPNClient(session, email, password)
        await client.login()
        return await client.get_assignments()


async def _async_discover_channels(
    hass: HomeAssistant,
    email: str,
    password: str,
    nmis: list[str],
) -> dict[str, list[str]]:
    """Return the energy channels in each meter's recent data.

    A meter whose sample cannot be read gets no channels here; the default
    channels are used once syncing finds its data.
    """
    last_day = latest_published_day(dt_util.utcnow())
    first_day = last_day - timedelta(days=DISCOVERY_DAYS - 1)
    found: dict[str, list[str]] = {}
    with portal_session(hass) as session:
        client = SAPNClient(session, email, password)
        await client.login()
        for nmi in nmis:
            found[nmi] = []
            try:
                text = await client.download_nem12(nmi, first_day, last_day)
                channels = await hass.async_add_executor_job(
                    summarize_nem12, text, nmi, first_day, last_day
                )
            except SAPNNoDataError:
                continue
            except SAPNLoginFailedError:
                raise
            except (SAPNPortalError, NEM12Error) as err:
                LOGGER.warning("Could not read recent SAPN data for %s: %s", nmi, err)
                continue
            found[nmi] = sorted(channels)
    return found


def _meter_label(meter: MeterAssignment) -> str:
    return meter.nmi if meter.name == meter.nmi else f"{meter.name} ({meter.nmi})"


class _MeterSteps:
    """Meter selection and channel naming shared by setup and options."""

    hass: HomeAssistant
    _email: str
    _password: str
    _defaults: Mapping[str, Any]
    _meters: dict[str, MeterAssignment]
    _excluded: list[MeterAssignment]
    _selected: list[str]
    _discovered: dict[str, list[str]]
    _channels: dict[str, dict[str, dict[str, str]]]
    _queue: list[str]

    def _init_steps(self, defaults: Mapping[str, Any]) -> None:
        self._email = ""
        self._password = ""
        self._defaults = defaults
        self._meters = {}
        self._excluded = []
        self._selected = []
        self._discovered = {}
        self._channels = {}
        self._queue = []

    async def _async_load_meters(self, email: str, password: str) -> str | None:
        """Sign in and list the account's meters; return an error key."""
        try:
            assignments = await _async_fetch_meters(self.hass, email, password)
        except Exception as err:  # noqa: BLE001
            return _error_key(err)
        self._email, self._password = email, password
        self._meters = {
            meter.nmi: meter
            for meter in assignments
            if meter.supports_interval_data is not False
        }
        self._excluded = [
            meter for meter in assignments if meter.supports_interval_data is False
        ]
        return None if self._meters else "no_interval_meters"

    def _options(self) -> dict[str, Any]:
        return {
            CONF_NMIS: list(self._selected),
            CONF_METER_NAMES: {nmi: self._meters[nmi].name for nmi in self._selected},
            CONF_CHANNELS: {nmi: self._channels.get(nmi, {}) for nmi in self._selected},
        }

    def _async_finish(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_meters(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose which meters to import."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = [nmi for nmi in user_input[CONF_NMIS] if nmi in self._meters]
            if not selected:
                errors["base"] = "no_meters_selected"
            else:
                try:
                    self._discovered = await _async_discover_channels(
                        self.hass, self._email, self._password, selected
                    )
                except Exception as err:  # noqa: BLE001
                    errors["base"] = _error_key(err)
                else:
                    self._selected = selected
                    self._queue = list(selected)
                    return await self.async_step_channels()

        default = [
            nmi for nmi in self._defaults.get(CONF_NMIS, []) if nmi in self._meters
        ] or list(self._meters)
        schema = vol.Schema(
            {
                vol.Required(CONF_NMIS, default=default): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=nmi, label=_meter_label(meter))
                            for nmi, meter in self._meters.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        excluded = ", ".join(
            f"{_meter_label(meter)}: {meter.meter_type_label}"
            for meter in self._excluded
        )
        return self.async_show_form(  # type: ignore[attr-defined,no-any-return]
            step_id="meters",
            data_schema=schema,
            errors=errors,
            description_placeholders={"excluded": excluded or "none"},
        )

    async def async_step_channels(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Name each channel of one meter and choose how it is used."""
        nmi = self._queue[0]
        configured = self._defaults.get(CONF_CHANNELS, {}).get(nmi, {})
        channels = sorted(set(self._discovered.get(nmi, [])) | set(configured))

        if channels and user_input is not None:
            self._channels[nmi] = {
                channel: {
                    CONF_CHANNEL_NAME: (
                        str(user_input[f"{channel} name"]).strip() or channel
                    ),
                    CONF_CHANNEL_TYPE: user_input[f"{channel} use"],
                }
                for channel in channels
            }
        if not channels or user_input is not None:
            # A meter with no recent data gets default channels once SAPN
            # returns some.
            self._channels.setdefault(nmi, {})
            self._queue.pop(0)
            if self._queue:
                return await self.async_step_channels()
            return self._async_finish()

        fields: dict[Any, Any] = {}
        for channel in channels:
            name, channel_type = channel_settings(self._defaults, nmi, channel)
            fields[vol.Required(f"{channel} name", default=name)] = TextSelector()
            fields[vol.Required(f"{channel} use", default=channel_type)] = (
                CHANNEL_TYPE_SELECTOR
            )
        return self.async_show_form(  # type: ignore[attr-defined,no-any-return]
            step_id="channels",
            data_schema=vol.Schema(fields),
            description_placeholders={"meter": _meter_label(self._meters[nmi])},
        )


class SAPNConfigFlow(_MeterSteps, ConfigFlow, domain=DOMAIN):
    """Set up SA Power Networks Meter Data."""

    VERSION = 5

    def __init__(self) -> None:
        """Initialize the flow."""
        self._init_steps({})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: SAPNConfigEntry) -> SAPNOptionsFlow:
        """Return the options flow."""
        return SAPNOptionsFlow()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Ask for the portal login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.casefold())
            self._abort_if_unique_id_configured()
            if error := await self._async_load_meters(email, user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return await self.async_step_meters()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA,
                {CONF_EMAIL: user_input[CONF_EMAIL]} if user_input else {},
            ),
            errors=errors,
        )

    def _async_finish(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title=self._email,
            data={CONF_EMAIL: self._email, CONF_PASSWORD: self._password},
            options=self._options(),
        )

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """Start reauthentication after SAPN rejects the login."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        email = entry.data[CONF_EMAIL]
        errors: dict[str, str] = {}
        if user_input is not None:
            if error := await self._async_load_meters(email, user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"email": email},
        )


CONF_METER = "meter"
RATE_DAYS_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(RATE_DAYS),
        mode=SelectSelectorMode.DROPDOWN,
        translation_key="rate_days",
    )
)
TIME_FORMAT = "%H:%M"


def _price_selector(unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=-1000,
            max=1000,
            step="any",
            mode=NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _clock(value: str) -> str:
    minutes = parse_minutes(value)
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def _describe_charge(charge: Mapping[str, Any]) -> str:
    unit = "a month" if charge.get(CONF_CHARGE_PERIOD) == "month" else "a day"
    return f"{charge[CONF_CHARGE_NAME]}: ${charge[CONF_CHARGE_AMOUNT]:g} {unit}"


def _describe_demand(charge: Mapping[str, Any]) -> str:
    start = _clock(charge.get(CONF_RATE_START, "00:00"))
    end = _clock(charge.get(CONF_RATE_END, "00:00"))
    when = "all day" if start == end else f"{start}-{end}"
    basis = "yearly peak" if charge.get(CONF_DEMAND_BASIS) == "year" else "monthly peak"
    measure = (
        "daily average"
        if charge.get(CONF_DEMAND_MEASURE) == "daily_average"
        else "highest half hour"
    )
    text = (
        f"{charge[CONF_RATE_NAME]}: ${charge[CONF_DEMAND_PRICE]:g}/kVA a month on "
        f"the {basis} ({measure}), {when}, {charge.get(CONF_RATE_DAYS, RATE_DAYS_ALL)}"
    )
    if months := charge.get(CONF_DEMAND_MONTHS):
        text += ", months " + ", ".join(str(m) for m in months)
    if charge.get(CONF_DEMAND_MINIMUM):
        text += f", at least {charge[CONF_DEMAND_MINIMUM]:g} kVA"
    return text


class SAPNOptionsFlow(_MeterSteps, OptionsFlow):
    """Change the imported meters and channels, and each meter's costs."""

    config_entry: SAPNConfigEntry
    _schedules: dict[str, dict[str, Any]]
    _cost_nmi: str
    _edit_index: int | None = None

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose what to change."""
        return self.async_show_menu(
            step_id="init", menu_options=["edit_meters", "cost"]
        )

    async def async_step_edit_meters(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Refresh the account's meters, then show the meter selection."""
        self._init_steps(self.config_entry.options)
        if error := await self._async_load_meters(
            self.config_entry.data[CONF_EMAIL],
            self.config_entry.data[CONF_PASSWORD],
        ):
            return self.async_abort(reason=error)
        return await self.async_step_meters()

    def _options(self) -> dict[str, Any]:
        options = super()._options()
        kept = {
            nmi: schedule
            for nmi, schedule in self.config_entry.options.get(
                CONF_COST_SCHEDULES, {}
            ).items()
            if nmi in self._selected
        }
        if kept:
            options[CONF_COST_SCHEDULES] = kept
        return options

    def _async_finish(self) -> ConfigFlowResult:
        return self.async_create_entry(data=self._options())

    # Cost schedules

    def _meter_label_for(self, nmi: str) -> str:
        name = self.config_entry.options.get(CONF_METER_NAMES, {}).get(nmi, nmi)
        return nmi if name == nmi else f"{name} ({nmi})"

    def _channel_names(self, nmi: str) -> dict[str, str]:
        """Return ``{channel: name}`` for the meter's channels that are used."""
        options = self.config_entry.options
        channels = set(options.get(CONF_CHANNELS, {}).get(nmi, {})) or {
            "E1",
            "E2",
            "B1",
        }
        names = {}
        for channel in sorted(channels):
            name, channel_type = channel_settings(options, nmi, channel)
            if channel_type != CHANNEL_IGNORE:
                names[channel] = name
        return names

    def _describe_rate(self, nmi: str, rate: Mapping[str, Any]) -> str:
        channel = rate[CONF_RATE_CHANNEL]
        label = self._channel_names(nmi).get(channel, channel)
        start = _clock(rate.get(CONF_RATE_START, "00:00"))
        end = _clock(rate.get(CONF_RATE_END, "00:00"))
        when = "all day" if start == end else f"{start}-{end}"
        days = rate.get(CONF_RATE_DAYS, RATE_DAYS_ALL)
        text = f"{rate[CONF_RATE_NAME]} ({label}): {rate[CONF_RATE_PRICE]:g} c/kWh"
        if rate.get(CONF_RATE_LIMIT):
            text += (
                f" up to {rate[CONF_RATE_LIMIT]:g} kWh a day, then "
                f"{rate.get(CONF_RATE_PRICE_ABOVE, rate[CONF_RATE_PRICE]):g} c/kWh"
            )
        return f"{text}, {when}, {days}"

    async def async_step_cost(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Start editing cost schedules."""
        self._schedules = deepcopy(
            dict(self.config_entry.options.get(CONF_COST_SCHEDULES, {}))
        )
        return await self.async_step_cost_schedules()

    async def async_step_cost_schedules(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose the meter whose costs to edit."""
        nmis = list(self.config_entry.options.get(CONF_NMIS, []))
        if user_input is not None and user_input[CONF_METER] in nmis:
            self._cost_nmi = user_input[CONF_METER]
            return await self.async_step_cost_menu()
        if len(nmis) == 1:
            self._cost_nmi = nmis[0]
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="cost_schedules",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_METER, default=nmis[0]): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=nmi, label=self._meter_label_for(nmi)
                                )
                                for nmi in nmis
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_cost_menu(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show a meter's rates and what can be done with them."""
        nmi = self._cost_nmi
        self._edit_index = None
        schedule = self._schedules.get(nmi, {})
        rates = schedule.get(CONF_RATES, [])
        charges = schedule.get(CONF_CHARGES, [])
        demand = schedule.get(CONF_DEMAND, [])
        menu = ["add_rate"]
        if rates:
            menu.extend(["edit_rate", "remove_rate"])
        menu.append("supply_charge")
        menu.append("add_charge")
        if charges:
            menu.append("remove_charge")
        menu.append("add_demand")
        if demand:
            menu.append("remove_demand")
        menu.extend(["cost_settings", "import_rates"])
        if len(self.config_entry.options.get(CONF_NMIS, [])) > 1:
            menu.append("cost_schedules")
        menu.append("cost_save")
        lines = [f"- {self._describe_rate(nmi, rate)}" for rate in rates]
        if supply := schedule.get(CONF_SUPPLY_CHARGE):
            lines.append(f"- Supply charge: ${supply:g} a day")
        lines.extend(f"- {_describe_charge(charge)}" for charge in charges)
        lines.extend(f"- {_describe_demand(charge)}" for charge in demand)
        if schedule.get(CONF_GST):
            lines.append("- GST is added to charges")
        if schedule.get(CONF_POWER_FACTOR):
            lines.append(f"- Power factor {schedule[CONF_POWER_FACTOR]:g}")
        return self.async_show_menu(
            step_id="cost_menu",
            menu_options=menu,
            description_placeholders={
                "meter": self._meter_label_for(nmi),
                "rates": "\n".join(lines) or "No rates yet.",
            },
        )

    async def async_step_add_rate(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Add a rate for one of the meter's channels."""
        nmi = self._cost_nmi
        errors: dict[str, str] = {}
        channels = self._channel_names(nmi)
        if user_input is not None:
            limit = user_input.get(CONF_RATE_LIMIT) or None
            above = user_input.get(CONF_RATE_PRICE_ABOVE)
            if limit and above is None:
                errors["base"] = "limit_needs_price"
            else:
                rate: dict[str, Any] = {
                    CONF_RATE_NAME: user_input[CONF_RATE_NAME].strip(),
                    CONF_RATE_CHANNEL: user_input[CONF_RATE_CHANNEL],
                    CONF_RATE_PRICE: user_input[CONF_RATE_PRICE],
                    CONF_RATE_START: user_input[CONF_RATE_START],
                    CONF_RATE_END: user_input[CONF_RATE_END],
                    CONF_RATE_DAYS: user_input[CONF_RATE_DAYS],
                }
                if limit:
                    rate[CONF_RATE_LIMIT] = limit
                    rate[CONF_RATE_PRICE_ABOVE] = above
                rates = self._schedules.setdefault(nmi, {}).setdefault(CONF_RATES, [])
                if self._edit_index is None:
                    rates.append(rate)
                else:
                    rates[self._edit_index] = rate
                return await self.async_step_cost_menu()

        schema = vol.Schema(
            {
                vol.Required(CONF_RATE_NAME): TextSelector(),
                vol.Required(CONF_RATE_CHANNEL, default=next(iter(channels))): (
                    SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=channel, label=f"{channel} ({name})"
                                )
                                for channel, name in channels.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                ),
                vol.Required(CONF_RATE_PRICE): _price_selector("c/kWh"),
                vol.Required(CONF_RATE_START, default="00:00:00"): TimeSelector(),
                vol.Required(CONF_RATE_END, default="00:00:00"): TimeSelector(),
                vol.Required(CONF_RATE_DAYS, default=RATE_DAYS_ALL): (
                    RATE_DAYS_SELECTOR
                ),
                vol.Optional(CONF_RATE_LIMIT): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=10000,
                        step="any",
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kWh",
                    )
                ),
                vol.Optional(CONF_RATE_PRICE_ABOVE): _price_selector("c/kWh"),
            }
        )
        editing = self._edit_index is not None
        if user_input is None and editing:
            user_input = self._schedules[nmi][CONF_RATES][self._edit_index]
        return self.async_show_form(
            step_id="edit_rate_details" if editing else "add_rate",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={"meter": self._meter_label_for(nmi)},
        )

    async def async_step_edit_rate(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose a rate to change."""
        nmi = self._cost_nmi
        rates = self._schedules.get(nmi, {}).get(CONF_RATES, [])
        if user_input is not None and int(user_input["rate"]) < len(rates):
            self._edit_index = int(user_input["rate"])
            return await self.async_step_add_rate()
        return self.async_show_form(
            step_id="edit_rate",
            data_schema=vol.Schema(
                {
                    vol.Required("rate"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=str(index),
                                    label=self._describe_rate(nmi, rate),
                                )
                                for index, rate in enumerate(rates)
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_edit_rate_details(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Change the chosen rate."""
        return await self.async_step_add_rate(user_input)

    async def async_step_remove_rate(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Remove rates from the meter."""
        nmi = self._cost_nmi
        rates = self._schedules.get(nmi, {}).get(CONF_RATES, [])
        if user_input is not None:
            remove = {int(index) for index in user_input["rates"]}
            self._schedules[nmi][CONF_RATES] = [
                rate for index, rate in enumerate(rates) if index not in remove
            ]
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="remove_rate",
            data_schema=vol.Schema(
                {
                    vol.Required("rates"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=str(index),
                                    label=self._describe_rate(nmi, rate),
                                )
                                for index, rate in enumerate(rates)
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_supply_charge(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Set the daily supply charge."""
        nmi = self._cost_nmi
        if user_input is not None:
            self._schedules.setdefault(nmi, {})[CONF_SUPPLY_CHARGE] = user_input[
                CONF_SUPPLY_CHARGE
            ]
            return await self.async_step_cost_menu()
        current = self._schedules.get(nmi, {}).get(CONF_SUPPLY_CHARGE, 0)
        return self.async_show_form(
            step_id="supply_charge",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SUPPLY_CHARGE, default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=1000,
                            step="any",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
            description_placeholders={"meter": self._meter_label_for(nmi)},
        )

    async def async_step_add_charge(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Add a fixed charge such as an access or metering charge."""
        nmi = self._cost_nmi
        if user_input is not None:
            charge = {
                CONF_CHARGE_NAME: user_input[CONF_CHARGE_NAME].strip(),
                CONF_CHARGE_AMOUNT: user_input[CONF_CHARGE_AMOUNT],
                CONF_CHARGE_PERIOD: user_input[CONF_CHARGE_PERIOD],
            }
            self._schedules.setdefault(nmi, {}).setdefault(CONF_CHARGES, []).append(
                charge
            )
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="add_charge",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CHARGE_NAME): TextSelector(),
                    vol.Required(CONF_CHARGE_AMOUNT): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100000,
                            step="any",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_CHARGE_PERIOD, default=CHARGE_PERIOD_DAY
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(CHARGE_PERIODS),
                            translation_key="charge_period",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            description_placeholders={"meter": self._meter_label_for(nmi)},
        )

    async def async_step_remove_charge(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Remove fixed charges."""
        return await self._async_remove_items(
            "remove_charge", CONF_CHARGES, _describe_charge, user_input
        )

    async def async_step_add_demand(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Add a charge on the highest demand in a month or year."""
        nmi = self._cost_nmi
        if user_input is not None:
            demand = {
                CONF_RATE_NAME: user_input[CONF_RATE_NAME].strip(),
                CONF_DEMAND_PRICE: user_input[CONF_DEMAND_PRICE],
                CONF_RATE_START: user_input[CONF_RATE_START],
                CONF_RATE_END: user_input[CONF_RATE_END],
                CONF_RATE_DAYS: user_input[CONF_RATE_DAYS],
                CONF_DEMAND_BASIS: user_input[CONF_DEMAND_BASIS],
                CONF_DEMAND_MEASURE: user_input[CONF_DEMAND_MEASURE],
            }
            if months := user_input.get(CONF_DEMAND_MONTHS):
                demand[CONF_DEMAND_MONTHS] = sorted(int(m) for m in months)
            if minimum := user_input.get(CONF_DEMAND_MINIMUM):
                demand[CONF_DEMAND_MINIMUM] = minimum
            self._schedules.setdefault(nmi, {}).setdefault(CONF_DEMAND, []).append(
                demand
            )
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="add_demand",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_RATE_NAME): TextSelector(),
                    vol.Required(CONF_DEMAND_PRICE): _price_selector("$/kVA a month"),
                    vol.Required(CONF_RATE_START, default="00:00:00"): TimeSelector(),
                    vol.Required(CONF_RATE_END, default="00:00:00"): TimeSelector(),
                    vol.Required(CONF_RATE_DAYS, default=RATE_DAYS_ALL): SelectSelector(
                        SelectSelectorConfig(
                            options=list(RATE_DAYS),
                            translation_key="rate_days",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_DEMAND_MEASURE, default=DEMAND_MEASURE_HIGHEST
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(DEMAND_MEASURES),
                            translation_key="demand_measure",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_DEMAND_BASIS, default=DEMAND_BASIS_MONTH
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(DEMAND_BASES),
                            translation_key="demand_basis",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_DEMAND_MONTHS): SelectSelector(
                        SelectSelectorConfig(
                            options=[str(month) for month in range(1, 13)],
                            multiple=True,
                            translation_key="months",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_DEMAND_MINIMUM): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100000,
                            step="any",
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kVA",
                        )
                    ),
                }
            ),
            description_placeholders={"meter": self._meter_label_for(nmi)},
        )

    async def async_step_remove_demand(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Remove demand charges."""
        return await self._async_remove_items(
            "remove_demand", CONF_DEMAND, _describe_demand, user_input
        )

    async def _async_remove_items(
        self,
        step_id: str,
        key: str,
        describe: Any,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        nmi = self._cost_nmi
        items = self._schedules.get(nmi, {}).get(key, [])
        if user_input is not None:
            remove = {int(index) for index in user_input["items"]}
            kept = [item for index, item in enumerate(items) if index not in remove]
            if kept:
                self._schedules[nmi][key] = kept
            else:
                self._schedules[nmi].pop(key, None)
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required("items"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=str(index), label=describe(item))
                                for index, item in enumerate(items)
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_cost_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Set whether GST is added and the power factor used for demand."""
        nmi = self._cost_nmi
        schedule = self._schedules.setdefault(nmi, {})
        if user_input is not None:
            schedule[CONF_GST] = user_input[CONF_GST]
            if factor := user_input.get(CONF_POWER_FACTOR):
                schedule[CONF_POWER_FACTOR] = factor
            else:
                schedule.pop(CONF_POWER_FACTOR, None)
            return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="cost_settings",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_GST, default=bool(schedule.get(CONF_GST))
                        ): BooleanSelector(),
                        vol.Optional(CONF_POWER_FACTOR): NumberSelector(
                            NumberSelectorConfig(
                                min=0.1,
                                max=1,
                                step="any",
                                mode=NumberSelectorMode.BOX,
                            )
                        ),
                    }
                ),
                {CONF_POWER_FACTOR: schedule.get(CONF_POWER_FACTOR)},
            ),
            description_placeholders={"meter": self._meter_label_for(nmi)},
        )

    async def async_step_import_rates(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Replace the meter's schedule with one from an import file."""
        nmi = self._cost_nmi
        errors: dict[str, str] = {}
        placeholders = {"meter": self._meter_label_for(nmi), "problem": ""}
        if user_input is not None:
            try:
                schedule = import_schedule(
                    user_input["schedule"], self._channel_names(nmi), nmi
                )
            except ScheduleImportError as err:
                errors["base"] = "import_failed"
                placeholders["problem"] = str(err)
            else:
                self._schedules[nmi] = schedule
                return await self.async_step_cost_menu()
        return self.async_show_form(
            step_id="import_rates",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required("schedule"): TextSelector(
                            TextSelectorConfig(multiline=True)
                        )
                    }
                ),
                user_input,
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_cost_save(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Save every meter's cost schedule."""
        options = dict(self.config_entry.options)
        schedules = {
            nmi: schedule
            for nmi, schedule in self._schedules.items()
            if any(
                schedule.get(key)
                for key in (CONF_RATES, CONF_SUPPLY_CHARGE, CONF_CHARGES, CONF_DEMAND)
            )
        }
        if schedules:
            options[CONF_COST_SCHEDULES] = schedules
        else:
            options.pop(CONF_COST_SCHEDULES, None)
        return self.async_create_entry(data=options)
