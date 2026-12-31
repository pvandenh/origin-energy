"""Sensors for the Origin Energy (Kraken) integration.

Every field here has actually been observed in a captured API response.
`daily_usage` sensors come from a GraphQL query and are unit-converted
to kWh/AUD regardless of what unit Origin reports internally (see
api.py's _convert) - so these are always kWh/AUD, never Wh/cents.

usage_cost_aud/supply_cost_aud/earnings_aud can legitimately show
"unknown" even once consumed_kwh/feed_in_kwh have real numbers - Origin
itself flags this via has_missing_costs when its own cost reconciliation
hasn't caught up yet (observed for several days on a brand-new account).
That's Origin's own data lag, not a bug in this integration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import homeassistant.util.dt as dt_util

from .const import CONF_ORIGIN_ACCOUNT_ID, DOMAIN
from .entity import (
    OriginEnergyEntity,
    OriginEnergyMonitorEntity,
    OriginEnergyVehicleEntity,
    async_add_vehicle_entities,
    dig,
    normalize_charge_status,
)


@dataclass(frozen=True, kw_only=True)
class OriginEnergySensorDescription(SensorEntityDescription):
    """Adds a value_fn that pulls this sensor's value out of coordinator data."""

    value_fn: Callable[[dict[str, Any]], Any] = lambda data: None


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


# account-billing-details reports balance in CENTS (1815 == $18.15). A
# positive raw value is a credit (confirmed: eligibleBalanceForRefund
# carries the same amount, and the portal says "in credit"). The sensor
# reports credit as positive and money owing as negative; flip this if a
# real debit ever shows the wrong way round.
BALANCE_RAW_POSITIVE_IS_CREDIT = True


def _cents_to_aud(raw: Any) -> float | None:
    """Origin's billing figures are reported in CENTS (1815 == $18.15)."""
    if raw is None:
        return None
    try:
        return round(float(raw) / 100, 2)
    except (TypeError, ValueError):
        return None


def _balance_to_aud(raw: Any) -> float | None:
    """`balance` (cents) -> AUD, credit positive / owing negative."""
    dollars = _cents_to_aud(raw)
    if dollars is None:
        return None
    return dollars if BALANCE_RAW_POSITIVE_IS_CREDIT else -dollars


def _raw_balance(d: dict[str, Any]) -> Any:
    """Prefer billing-details' balance (the field confirmed in a capture),
    falling back to account-info's."""
    value = dig(d, "billing_details", "balance")
    return value if value is not None else dig(d, "account_info", "balance")


def _balance_status(raw: Any) -> str | None:
    """Plain-English credit/owing/settled state, independent of sign display."""
    dollars = _cents_to_aud(raw)
    if dollars is None:
        return None
    if dollars == 0:
        return "settled"
    return "credit" if dollars > 0 else "owing"


SENSOR_DESCRIPTIONS: tuple[OriginEnergySensorDescription, ...] = (
    # -- account_info --------------------------------------------------
    OriginEnergySensorDescription(
        key="balance",
        translation_key="balance",
        device_class=SensorDeviceClass.MONETARY,
        # Currency not returned by the API - inferred from Origin being an
        # AU-only retailer. Converted from cents; credit positive.
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _balance_to_aud(_raw_balance(d)),
    ),
    OriginEnergySensorDescription(
        key="balance_status",
        translation_key="balance_status",
        device_class=SensorDeviceClass.ENUM,
        options=["credit", "owing", "settled"],
        value_fn=lambda d: _balance_status(_raw_balance(d)),
    ),
    OriginEnergySensorDescription(
        key="bill_period_start",
        translation_key="bill_period_start",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda d: _parse_date(
            dig(d, "account_info", "billPeriodStartDate")
        ),
    ),
    OriginEnergySensorDescription(
        key="bill_period_end",
        translation_key="bill_period_end",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda d: _parse_date(dig(d, "account_info", "billPeriodEndDate")),
    ),
    OriginEnergySensorDescription(
        key="cost_to_date",
        translation_key="cost_to_date",
        device_class=SensorDeviceClass.MONETARY,
        # account-info returns these already in dollars (unlike the
        # GraphQL usage endpoint, which is explicit about CENT/WATT_HOUR
        # and needs conversion) - no unitsOfMeasure field here to confirm
        # against, inferred from the numbers being sensible as dollars.
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: dig(d, "account_info", "costToDate"),
    ),
    OriginEnergySensorDescription(
        key="cost_per_day",
        translation_key="cost_per_day",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "account_info", "costPerDay"),
    ),
    OriginEnergySensorDescription(
        key="predicted_bill",
        translation_key="predicted_bill",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "account_info", "predictedBill"),
    ),
    # -- billing_details: account -----------------------------------
    OriginEnergySensorDescription(
        key="account_number",
        translation_key="account_number",
        entity_registry_enabled_default=True,
        value_fn=lambda d: dig(
            d, "billing_details", "accountDetails", "accountNumber"
        ),
    ),
    OriginEnergySensorDescription(
        key="account_state",
        translation_key="account_state",
        value_fn=lambda d: dig(d, "billing_details", "accountDetails", "accountState"),
    ),
    OriginEnergySensorDescription(
        key="move_in_date",
        translation_key="move_in_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda d: _parse_date(
            dig(d, "billing_details", "accountDetails", "moveInDate")
        ),
    ),
    OriginEnergySensorDescription(
        key="active_product_code",
        translation_key="active_product_code",
        entity_registry_enabled_default=False,  # diagnostic / rarely needed
        value_fn=lambda d: dig(
            d,
            "billing_details",
            "accountDetails",
            "services",
            0,
            "activeAgreement",
            "productCode",
        ),
    ),
    OriginEnergySensorDescription(
        key="active_agreement_valid_to",
        translation_key="active_agreement_valid_to",
        device_class=SensorDeviceClass.DATE,
        entity_registry_enabled_default=False,
        value_fn=lambda d: _parse_date(
            dig(
                d,
                "billing_details",
                "accountDetails",
                "services",
                0,
                "activeAgreement",
                "validTo",
            )
        ),
    ),
    # -- billing_details: balances ------------------------------------
    OriginEnergySensorDescription(
        key="eligible_balance_for_refund",
        translation_key="eligible_balance_for_refund",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda d: _cents_to_aud(
            dig(d, "billing_details", "eligibleBalanceForRefund")
        ),
    ),
    OriginEnergySensorDescription(
        key="eligible_balance_for_transfer",
        translation_key="eligible_balance_for_transfer",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda d: _cents_to_aud(
            dig(d, "billing_details", "eligibleBalanceForTransfer")
        ),
    ),
    # -- billing_details: payment schedule ------------------------------
    OriginEnergySensorDescription(
        key="payment_amount",
        translation_key="payment_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: dig(
            d, "billing_details", "paymentSchedule", "paymentAmount"
        ),
    ),
    OriginEnergySensorDescription(
        key="payment_frequency",
        translation_key="payment_frequency",
        entity_registry_enabled_default=False,
        value_fn=lambda d: dig(
            d, "billing_details", "paymentSchedule", "paymentFrequency"
        ),
    ),
    # -- billing_details: due bills - empty on this account so far ------
    OriginEnergySensorDescription(
        key="due_bills_count",
        translation_key="due_bills_count",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(dig(d, "billing_details", "dueBills", default=[]) or []),
    ),
    # -- upcoming_bill ---------------------------------------------------
    OriginEnergySensorDescription(
        key="upcoming_bill_period_end",
        translation_key="upcoming_bill_period_end",
        device_class=SensorDeviceClass.DATE,
        entity_registry_enabled_default=False,  # duplicates account_info's for now
        value_fn=lambda d: _parse_date(
            dig(d, "upcoming_bill", "billPeriodEndDate")
        ),
    ),
    # -- transactions -----------------------------------------------------
    OriginEnergySensorDescription(
        key="transaction_count",
        translation_key="transaction_count",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda d: len(dig(d, "transactions", default=[]) or []),
    ),
    # -- daily_usage (GraphQL, unit-converted to kWh/AUD - see api.py) ----
    OriginEnergySensorDescription(
        key="daily_consumed",
        translation_key="daily_consumed",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: dig(d, "daily_usage", "consumed_kwh"),
    ),
    OriginEnergySensorDescription(
        key="daily_feed_in",
        translation_key="daily_feed_in",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: dig(d, "daily_usage", "feed_in_kwh"),
    ),
    OriginEnergySensorDescription(
        key="daily_total_cost",
        translation_key="daily_total_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: dig(d, "daily_usage", "total_cost_aud"),
    ),
    OriginEnergySensorDescription(
        key="daily_usage_cost",
        translation_key="daily_usage_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,  # often null - see docstring
        value_fn=lambda d: dig(d, "daily_usage", "usage_cost_aud"),
    ),
    OriginEnergySensorDescription(
        key="daily_supply_cost",
        translation_key="daily_supply_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda d: dig(d, "daily_usage", "supply_cost_aud"),
    ),
    OriginEnergySensorDescription(
        key="daily_earnings",
        translation_key="daily_earnings",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,  # often null - see docstring
        value_fn=lambda d: dig(d, "daily_usage", "earnings_aud"),
    ),
)


# Spike: Origin's own display text, passed through unparsed ("Today",
# "7:00pm", ...). Hangs off the spike coordinator, not the account one.
SPIKE_SENSOR_DESCRIPTIONS: tuple[OriginEnergySensorDescription, ...] = (
    OriginEnergySensorDescription(
        key="spike_status",
        translation_key="spike_status",
        value_fn=lambda d: dig(d, "dashboard", "widgetVersion"),
    ),
    OriginEnergySensorDescription(
        key="spike_event_date",
        translation_key="spike_event_date",
        value_fn=lambda d: dig(d, "dashboard", "event", "date"),
    ),
    OriginEnergySensorDescription(
        key="spike_event_start",
        translation_key="spike_event_start",
        value_fn=lambda d: dig(d, "dashboard", "event", "startTime"),
    ),
    OriginEnergySensorDescription(
        key="spike_event_end",
        translation_key="spike_event_end",
        value_fn=lambda d: dig(d, "dashboard", "event", "endTime"),
    ),
    OriginEnergySensorDescription(
        key="spike_event_id",
        translation_key="spike_event_id",
        entity_registry_enabled_default=False,  # diagnostic
        value_fn=lambda d: dig(d, "dashboard", "event", "id"),
    ),
)


# --- Home energy monitor (Origin Loop) --------------------------------------

# Money figures from the VPP endpoints (savings, VPP credits, event credit)
# have only ever been observed as 0, so their unit is unconfirmed. Origin's
# billing-details figures are cents, but account-info's are dollars, so there
# is no safe inference. Assumed whole dollars; once a real non-zero value
# shows up, compare it to the portal and set this to 100 if it is cents.
VPP_MONEY_DIVISOR = 1


def _vpp_money(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return round(float(raw) / VPP_MONEY_DIVISOR, 2)
    except (TypeError, ValueError):
        return None


def _round(raw: Any, digits: int = 3) -> float | None:
    """Origin returns long floats (0.8347913888888888); keep sensors tidy."""
    if raw is None:
        return None
    try:
        return round(float(raw), digits)
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: str | None) -> datetime | None:
    """ISO timestamp -> timezone-aware datetime (HA requires aware values)."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt_util.parse_datetime(value)
    except ValueError:  # some HA versions raise instead of returning None
        return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_util.UTC)


def _latest_vpp_event(d: dict[str, Any]) -> tuple[dict[str, Any] | None, datetime | None]:
    """The most recent VPP event by start time, or (None, None).

    eventHistory.events has only ever been observed empty, so the ordering is
    unknown - pick by parsed startDate rather than trusting list position.
    """
    events = dig(d, "vpp", "eventHistory", "events", default=[]) or []
    best: dict[str, Any] | None = None
    best_start: datetime | None = None
    for event in events:
        if not isinstance(event, dict):
            continue
        start = _parse_datetime(event.get("startDate"))
        if start is None:
            continue
        if best_start is None or start > best_start:
            best, best_start = event, start
    return best, best_start


# Live monitor. Origin names these fields "...Kwh" but they are instantaneous
# power in kW: in both captured samples solar == load + battery
# (1.099 = 0.86 + 0.239, 1.138 = 0.851 + 0.287) with grid at 0.
MONITOR_SENSOR_DESCRIPTIONS: tuple[OriginEnergySensorDescription, ...] = (
    OriginEnergySensorDescription(
        key="monitor_solar_power",
        translation_key="monitor_solar_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "live", "solarKwh"),
    ),
    OriginEnergySensorDescription(
        key="monitor_load_power",
        translation_key="monitor_load_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "live", "currentLoadKwh"),
    ),
    OriginEnergySensorDescription(
        key="monitor_grid_power",
        translation_key="monitor_grid_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        # Only ever observed as 0, so whether import and export are signed
        # (or one is dropped) is unconfirmed - passed through as-is.
        value_fn=lambda d: dig(d, "live", "gridKwh"),
    ),
    OriginEnergySensorDescription(
        key="monitor_battery_power",
        translation_key="monitor_battery_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        # Observed positive while the battery was CHARGING from surplus solar.
        # The sign during discharge hasn't been captured yet - passed through
        # as-is; check it against an evening reading.
        value_fn=lambda d: dig(d, "live", "batteryKwh"),
    ),
    OriginEnergySensorDescription(
        key="monitor_battery_charge",
        translation_key="monitor_battery_charge",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "live", "batteryCharge"),
    ),
    OriginEnergySensorDescription(
        key="monitor_last_updated",
        translation_key="monitor_last_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _parse_datetime(dig(d, "live", "updatedAt")),
    ),
)

# Slower VPP data: today's energy mix, savings, credits and event history.
VPP_SENSOR_DESCRIPTIONS: tuple[OriginEnergySensorDescription, ...] = (
    # -- energy-independence (period=day) ---------------------------------
    OriginEnergySensorDescription(
        key="home_independence",
        translation_key="home_independence",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: dig(d, "energy_independence", "independence"),
    ),
    OriginEnergySensorDescription(
        key="home_energy_from_solar",
        translation_key="home_energy_from_solar",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: _round(dig(d, "energy_independence", "solar", "kwh")),
    ),
    OriginEnergySensorDescription(
        key="home_energy_from_battery",
        translation_key="home_energy_from_battery",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: _round(dig(d, "energy_independence", "battery", "kwh")),
    ),
    OriginEnergySensorDescription(
        key="home_energy_from_grid",
        translation_key="home_energy_from_grid",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: _round(dig(d, "energy_independence", "grid", "kwh")),
    ),
    # -- savings-details ----------------------------------------------------
    OriginEnergySensorDescription(
        key="lifetime_savings",
        translation_key="lifetime_savings",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _vpp_money(dig(d, "savings_details", "lifetimeSavings")),
    ),
    OriginEnergySensorDescription(
        key="lifetime_vpp_credits",
        translation_key="lifetime_vpp_credits",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _vpp_money(dig(d, "savings_details", "lifetimeVppCredits")),
    ),
    OriginEnergySensorDescription(
        key="average_daily_savings",
        translation_key="average_daily_savings",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        value_fn=lambda d: _vpp_money(dig(d, "savings_details", "averageDailySavings")),
    ),
    OriginEnergySensorDescription(
        key="co2_savings",
        translation_key="co2_savings",
        entity_registry_enabled_default=False,  # unit never observed (only 0)
        value_fn=lambda d: dig(d, "savings_details", "co2Savings"),
    ),
    # -- savings-history: last entry is the current month ----------------------
    OriginEnergySensorDescription(
        key="savings_month_energy_cost",
        translation_key="savings_month_energy_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _vpp_money(
            dig(d, "savings_history", -1, "savings", "energyCost")
        ),
    ),
    OriginEnergySensorDescription(
        key="savings_month_fit",
        translation_key="savings_month_fit",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _vpp_money(dig(d, "savings_history", -1, "savings", "fit")),
    ),
    OriginEnergySensorDescription(
        key="savings_month_vpp_credits",
        translation_key="savings_month_vpp_credits",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        state_class=SensorStateClass.TOTAL,
        value_fn=lambda d: _vpp_money(
            dig(d, "savings_history", -1, "savings", "vppCredits")
        ),
    ),
    # -- VPP graphql ------------------------------------------------------------
    OriginEnergySensorDescription(
        key="vpp_discharged_total",
        translation_key="vpp_discharged_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",  # unit assumed - only ever observed as 0
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: _round(dig(d, "vpp", "discharged", "total")),
    ),
    OriginEnergySensorDescription(
        key="vpp_credits",
        translation_key="vpp_credits",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        entity_registry_enabled_default=False,  # overlaps lifetime VPP credits
        value_fn=lambda d: _vpp_money(dig(d, "vpp", "credits", "amount")),
    ),
    OriginEnergySensorDescription(
        key="vpp_event_count",
        translation_key="vpp_event_count",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: len(dig(d, "vpp", "eventHistory", "events", default=[]) or []),
    ),
    OriginEnergySensorDescription(
        key="vpp_last_event_start",
        translation_key="vpp_last_event_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: _latest_vpp_event(d)[1],
    ),
    OriginEnergySensorDescription(
        key="vpp_last_event_energy",
        translation_key="vpp_last_event_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement="kWh",
        value_fn=lambda d: _round((_latest_vpp_event(d)[0] or {}).get("energyKWH")),
    ),
    OriginEnergySensorDescription(
        key="vpp_last_event_credit",
        translation_key="vpp_last_event_credit",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="AUD",
        value_fn=lambda d: _vpp_money((_latest_vpp_event(d)[0] or {}).get("credit")),
    ),
)


@dataclass(frozen=True, kw_only=True)
class OriginEnergyVehicleSensorDescription(SensorEntityDescription):
    """Same idea as OriginEnergySensorDescription, but value_fn takes just
    this one vehicle's dict (not the whole coordinator.data)."""

    value_fn: Callable[[dict[str, Any]], Any] = lambda vehicle: None


VEHICLE_SENSOR_DESCRIPTIONS: tuple[OriginEnergyVehicleSensorDescription, ...] = (
    OriginEnergyVehicleSensorDescription(
        key="battery_level",
        translation_key="battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda v: dig(v, "chargeState", "soc"),
    ),
    OriginEnergyVehicleSensorDescription(
        key="vehicle_range",
        translation_key="vehicle_range",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement="km",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda v: dig(v, "chargeState", "vehicleRange"),
    ),
    OriginEnergyVehicleSensorDescription(
        key="charge_status",
        translation_key="charge_status",
        device_class=SensorDeviceClass.ENUM,
        options=["unplugged", "charging", "paused", "complete"],
        # Raw API values (e.g. "plugged_in_stopped") aren't friendly HA
        # states - normalize_charge_status collapses them to one of the
        # three options above, which strings.json then translates to
        # "Unplugged" / "Charging" / "Paused" for display.
        value_fn=lambda v: normalize_charge_status(dig(v, "chargeState", "status")),
    ),
    OriginEnergyVehicleSensorDescription(
        key="account_status",
        translation_key="ev_account_status",
        entity_registry_enabled_default=False,
        value_fn=lambda v: dig(v, "accountStatus"),
    ),
    OriginEnergyVehicleSensorDescription(
        key="target_battery_level",
        translation_key="target_battery_level",
        native_unit_of_measurement="%",
        entity_registry_enabled_default=False,
        value_fn=lambda v: dig(v, "activeSchedule", "targetBatteryLevel"),
    ),
    OriginEnergyVehicleSensorDescription(
        key="minimum_charge_limit",
        translation_key="minimum_charge_limit",
        native_unit_of_measurement="%",
        entity_registry_enabled_default=False,
        value_fn=lambda v: dig(v, "chargeState", "minimumChargeLimit"),
    ),
    OriginEnergyVehicleSensorDescription(
        key="maximum_charge_limit",
        translation_key="maximum_charge_limit",
        native_unit_of_measurement="%",
        entity_registry_enabled_default=False,
        value_fn=lambda v: dig(v, "chargeState", "maximumChargeLimit"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    coordinator = runtime.coordinator
    ev_coordinator = runtime.ev_coordinator
    spike_coordinator = runtime.spike_coordinator
    monitor_coordinator = runtime.monitor_coordinator
    vpp_coordinator = runtime.vpp_coordinator
    origin_account_id = entry.data[CONF_ORIGIN_ACCOUNT_ID]

    async_add_entities(
        OriginEnergySensor(coordinator, entry.entry_id, origin_account_id, description)
        for description in SENSOR_DESCRIPTIONS
    )

    # Only create Spike entities if the Spike endpoint answered on startup,
    # so accounts that aren't on Spike don't get permanently-unavailable ones.
    if spike_coordinator.last_update_success:
        async_add_entities(
            OriginEnergySensor(
                spike_coordinator, entry.entry_id, origin_account_id, description
            )
            for description in SPIKE_SENSOR_DESCRIPTIONS
        )

    # Home energy monitor (Origin Loop): only for accounts with a battery, and
    # only for a coordinator whose first fetch succeeded, so a failed endpoint
    # doesn't leave permanently-unavailable entities.
    if monitor_coordinator is not None and monitor_coordinator.last_update_success:
        async_add_entities(
            OriginEnergyMonitorSensor(monitor_coordinator, origin_account_id, description)
            for description in MONITOR_SENSOR_DESCRIPTIONS
        )
    if vpp_coordinator is not None and vpp_coordinator.last_update_success:
        async_add_entities(
            OriginEnergyMonitorSensor(vpp_coordinator, origin_account_id, description)
            for description in VPP_SENSOR_DESCRIPTIONS
        )

    def _make_vehicle_sensors(vehicle_id: str) -> list[OriginEnergyVehicleSensor]:
        return [
            OriginEnergyVehicleSensor(ev_coordinator, origin_account_id, vehicle_id, d)
            for d in VEHICLE_SENSOR_DESCRIPTIONS
        ]

    async_add_vehicle_entities(
        ev_coordinator, async_add_entities, _make_vehicle_sensors
    )


class OriginEnergySensor(OriginEnergyEntity, SensorEntity):
    entity_description: OriginEnergySensorDescription

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)


class OriginEnergyMonitorSensor(OriginEnergyMonitorEntity, SensorEntity):
    entity_description: OriginEnergySensorDescription

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        # "Last updated" changes every poll and would flood Activity. HA's
        # logbook skips any sensor that has a unit_of_measurement attribute,
        # and timestamp sensors can't declare a real unit, so add an empty
        # one. Empty also stops the frontend treating the value as a number.
        if self.entity_description.key == "monitor_last_updated":
            return {"unit_of_measurement": ""}
        return None

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)


class OriginEnergyVehicleSensor(OriginEnergyVehicleEntity, SensorEntity):
    entity_description: OriginEnergyVehicleSensorDescription

    @property
    def native_value(self) -> Any:
        vehicle = self._vehicle_data
        return self.entity_description.value_fn(vehicle) if vehicle else None