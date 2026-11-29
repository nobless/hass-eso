"""Expose the stored-energy balance reported by ESO or Ignitis.

The ESO value comes from the portal's "Rodyti sukauptos energijos
kiekį" monthly series (see ESOClient.fetch_stored): the balance at the end
of the last closed month of the current bank year (Apr 1 – Mar 31). The
still-open month is always reported as 0 by ESO, so it is ignored; months
from a previous bank year are ignored too because that credit burned on
March 31. Ignitis reports the current balance without a monthly series.
"""

import asyncio
import logging
from datetime import datetime

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_last_statistics, statistics_during_period
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_ID, CONF_NAME, EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONSUMED,
    CONF_EXPORT_BALANCE,
    DOMAIN,
    CONF_PROVIDER,
    CONF_RETURNED,
    DEFAULT_PROVIDER,
    PROVIDER_IGNITIS,
    SUBENTRY_TYPE_OBJECT,
    signal_stored_updated,
    signal_import_status,
)

from .device import account_device_info, meter_device_info
from .meter_time import METER_TIMEZONE
from .object_details import FIELDS

_LOGGER = logging.getLogger(__name__)


async def _read_meter_statistics(hass, query, *args):
    """Keep Recorder reads and pending writes from blocking entity tasks."""
    recorder = get_instance(hass)
    try:
        async with asyncio.timeout(10):
            await recorder.async_block_till_done()
            return await recorder.async_add_executor_job(query, hass, *args)
    except TimeoutError:
        _LOGGER.warning("Recorder did not respond while refreshing ESO meter readings")
        return None


ESO_REPORT_DEVICE_FIELDS = (
    ("period", "ESO report period", None),
    ("assigned_generation_kw", "Assigned generation capacity", "kW"),
    ("permitted_generation_kw", "Permitted generation capacity", "kW"),
    ("peak_export_kw", "Peak grid export", "kW"),
    ("export_capacity_headroom_kw", "Export capacity headroom", "kW"),
    ("generation_limit_utilization_percent", "Generation limit utilization", "%"),
    ("generation_limit_exceedances", "Generation limit exceedances", None),
    ("estimated_annual_savings_eur", "Estimated annual settlement savings", "EUR"),
    ("recommended_settlement_method", "Recommended ESO settlement method", None),
    ("current_settlement_method", "Current ESO settlement method", None),
    ("estimated_battery_capacity_kwh", "Estimated battery capacity", "kWh"),
    ("estimated_summer_backup_hours", "Estimated summer backup", "h"),
    ("estimated_winter_backup_hours", "Estimated winter backup", "h"),
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities) -> None:
    """Add a stored-energy sensor for objects that track a balance."""
    meters = [sub for sub in entry.subentries.values() if sub.subentry_type == SUBENTRY_TYPE_OBJECT]
    if not meters:
        async_add_entities([ESOImportStatusSensor(entry)])
    for index, meter in enumerate(meters):
        async_add_entities(
            [ESOImportStatusSensor(entry, meter, primary=index == 0)],
            config_subentry_id=meter.subentry_id,
        )
    is_ignitis = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_IGNITIS
    for meter in meters:
        schedule = [ESONextRunSensor(entry, meter, "next_energy_import", "Next energy import")]
        if not is_ignitis:
            schedule.append(ESONextRunSensor(entry, meter, "next_eso_report", "Next ESO report"))
        async_add_entities(schedule, config_subentry_id=meter.subentry_id)
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_OBJECT:
            continue
        if subentry.data[CONF_ID] not in entry.runtime_data.object_ids:
            continue  # A newly added subentry gets its ID on reload.
        async_add_entities(
            [
                ESOLatestEnergySensor(entry, subentry, metric)
                for metric in (CONF_CONSUMED, CONF_RETURNED)
                if subentry.data.get(metric)
            ],
            config_subentry_id=subentry.subentry_id,
        )
        total_metrics = (CONF_CONSUMED, CONF_RETURNED) if is_ignitis else (CONF_CONSUMED,)
        for metric in total_metrics:
            if not subentry.data.get(metric):
                continue
            async_add_entities(
                [ESOTotalEnergySensor(entry, subentry, metric)],
                config_subentry_id=subentry.subentry_id,
            )
        async_add_entities(
            [
                ESOMonthlyEnergySensor(entry, subentry, metric)
                for metric in (CONF_CONSUMED, CONF_RETURNED)
                if subentry.data.get(metric)
            ],
            config_subentry_id=subentry.subentry_id,
        )
        if not is_ignitis:
            async_add_entities(
                [
                    ESOObjectDetailsSensor(entry, subentry),
                    ESOEnergyReportSensor(entry, subentry, "consumed", "ESO portal consumption this month", monthly=True),
                    ESOEnergyReportSensor(entry, subentry, "returned", "ESO portal export this month", monthly=True),
                    ESOEnergyReportSensor(entry, subentry, "consumed", "ESO report grid consumption"),
                    ESOEnergyReportSensor(entry, subentry, "returned", "ESO report grid export"),
                    ESOEnergyReportSensor(entry, subentry, "net", "ESO report net export"),
                    *(
                        ESOReportInfoSensor(entry, subentry, key, name, unit)
                        for key, name, unit in ESO_REPORT_DEVICE_FIELDS
                    ),
                ],
                config_subentry_id=subentry.subentry_id,
            )
        if not (
            subentry.data.get(CONF_RETURNED)
            or (is_ignitis and subentry.data.get(CONF_EXPORT_BALANCE))
        ):
            continue
        async_add_entities(
            [ESOStoredBankSensor(entry, subentry, is_ignitis)],
            config_subentry_id=subentry.subentry_id,
        )


class ESOLatestEnergySensor(RestoreSensor):
    """Show the latest hourly reading and its Energy Dashboard statistic ID."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, entry, subentry: ConfigSubentry, metric: str) -> None:
        self._entry = entry
        self._attr_device_info = meter_device_info(entry, subentry)
        object_id = subentry.data[CONF_ID]
        storage_id = entry.runtime_data.object_ids[object_id]
        self._key = (object_id, metric)
        self._attr_unique_id = f"{storage_id}_latest_{metric}"
        self._attr_translation_key = f"latest_hourly_energy_{metric}"
        self._attr_extra_state_attributes = {
            "statistic_id": f"{DOMAIN}:energy_{metric}_{storage_id}",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        if (state := await self.async_get_last_state()) is not None:
            if (timestamp := state.attributes.get("hour_start")) is not None:
                self._attr_extra_state_attributes["hour_start"] = timestamp
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_import_status(self._entry.entry_id), self._update
            )
        )
        self._update()
        self.async_on_remove(async_at_started(self.hass, self._read_at_start))

    @callback
    def _read_at_start(self, _hass: HomeAssistant) -> None:
        self.async_schedule_update_ha_state(force_refresh=True)

    async def async_update(self) -> None:
        statistic_id = self._attr_extra_state_attributes["statistic_id"]
        history = await _read_meter_statistics(
            self.hass, get_last_statistics, 1, statistic_id, False, {"state"}
        ) or {}
        if rows := history.get(statistic_id):
            row = rows[0]
            if row["state"] is not None:
                self._apply_reading(row["start"], row["state"])

    @callback
    def _update(self) -> None:
        if (reading := self._entry.runtime_data.latest_energy.get(self._key)) is None:
            return
        self._apply_reading(*reading)
        self.async_write_ha_state()

    def _apply_reading(self, timestamp: float, value: float) -> None:
        hour_start = dt_util.utc_from_timestamp(timestamp).isoformat()
        if hour_start < self._attr_extra_state_attributes.get("hour_start", ""):
            return
        self._attr_native_value = value
        self._attr_extra_state_attributes["hour_start"] = hour_start


class ESOTotalEnergySensor(SensorEntity):
    """Show cumulative energy from imported Recorder statistics."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, entry, subentry: ConfigSubentry, metric: str) -> None:
        self._entry = entry
        self._attr_device_info = meter_device_info(entry, subentry)
        storage_id = entry.runtime_data.object_ids[subentry.data[CONF_ID]]
        self._attr_translation_key = "total_energy_used" if metric == CONF_CONSUMED else "total_energy_returned"
        self._attr_unique_id = f"{storage_id}_total_{metric}"
        self._statistic_id = f"{DOMAIN}:energy_{metric}_{storage_id}"
        self._attr_extra_state_attributes = {"statistic_id": self._statistic_id}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_import_status(self._entry.entry_id), self._refresh
            )
        )

        # Recorder may still be starting while config entries are forwarded.
        # Schedule the first read outside platform setup to avoid a startup wait cycle.
        self.async_on_remove(async_at_started(self.hass, self._refresh_at_start))

    @callback
    def _refresh_at_start(self, _hass: HomeAssistant) -> None:
        self._refresh()

    @callback
    def _refresh(self) -> None:
        self.async_schedule_update_ha_state(force_refresh=True)

    async def async_update(self) -> None:
        history = await _read_meter_statistics(
            self.hass, get_last_statistics, 1, self._statistic_id, False, {"sum"}
        )
        if history is None:
            return
        rows = history.get(self._statistic_id)
        self._attr_native_value = rows[0]["sum"] if rows else None


class ESOMonthlyEnergySensor(ESOTotalEnergySensor):
    """Sum imported grid readings for the current Lithuanian calendar month."""

    def __init__(self, entry, subentry: ConfigSubentry, metric: str) -> None:
        super().__init__(entry, subentry, metric)
        storage_id = entry.runtime_data.object_ids[subentry.data[CONF_ID]]
        self._attr_unique_id = f"{storage_id}_monthly_{metric}"
        self._attr_translation_key = f"energy_{metric}_this_month"
        self._statistic_id = f"{DOMAIN}:energy_{metric}_{storage_id}"
        self._attr_extra_state_attributes = {"statistic_id": self._statistic_id}

    async def async_update(self) -> None:
        now = datetime.now(METER_TIMEZONE)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        history = await _read_meter_statistics(
            self.hass, statistics_during_period, start, now,
            {self._statistic_id}, "hour", None, {"state"},
        )
        if history is None:
            return
        readings = [
            row["state"] for row in history.get(self._statistic_id, ())
            if row.get("state") is not None
        ]
        self._attr_native_value = round(sum(readings), 6) if readings else None
        self._attr_extra_state_attributes["month"] = start.strftime("%Y-%m")


class ESOObjectDetailsSensor(RestoreSensor):
    """Show ESO's read-only connection and meter information."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "meter_details"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry, subentry: ConfigSubentry) -> None:
        self._entry = entry
        self._object_id = subentry.data[CONF_ID]
        self._attr_device_info = meter_device_info(entry, subentry)
        self._attr_unique_id = f"{entry.runtime_data.object_ids[self._object_id]}_details"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (state := await self.async_get_last_state()) is not None:
            self._attr_extra_state_attributes = {
                key: value for key, value in state.attributes.items()
                if key in FIELDS.values() or key == "assigned_power_plants"
            }
            self._attr_native_value = self._attr_extra_state_attributes.get("meter_type")
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_import_status(self._entry.entry_id), self._update_details
            )
        )
        self._update_details()

    @callback
    def _update_details(self) -> None:
        if details := self._entry.runtime_data.object_details.get(self._object_id):
            self._attr_extra_state_attributes = details
            self._attr_native_value = details.get("meter_type", "Available")
            self.async_write_ha_state()


class ESOEnergyReportSensor(RestoreSensor):
    """Show the default report for the meter and its published period."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, entry, subentry, metric, name, *, monthly=False):
        self._entry = entry
        self._object_id = subentry.data[CONF_ID]
        self._metric = metric
        self._monthly = monthly
        self._attr_translation_key = name.lower().replace(" ", "_")
        self._attr_device_info = meter_device_info(entry, subentry)
        source = "portal_monthly" if monthly else "report"
        self._attr_unique_id = f"{entry.runtime_data.object_ids[self._object_id]}_{source}_{metric}"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        if (state := await self.async_get_last_state()) is not None:
            self._attr_extra_state_attributes = {
                key: state.attributes[key] for key in ("report_period", "report_details", "last_refreshed")
                if key in state.attributes
            }
        self.async_on_remove(async_dispatcher_connect(
            self.hass, signal_import_status(self._entry.entry_id), self._refresh_report
        ))
        self._refresh_report()

    @callback
    def _refresh_report(self):
        runtime = self._entry.runtime_data
        reports = runtime.monthly_summaries if self._monthly else runtime.energy_reports
        if report := reports.get(self._object_id):
            self._attr_native_value = report.get(self._metric)
            self._attr_extra_state_attributes = {"report_period": report["period"]}
            if "last_refreshed" in report:
                self._attr_extra_state_attributes["last_refreshed"] = report["last_refreshed"]
            if self._metric == "net" or (self._monthly and self._metric == "consumed"):
                self._attr_extra_state_attributes["report_details"] = {
                    key: value for key, value in report.items()
                    if key not in {"period", "net", "consumed", "returned", "last_refreshed"}
                }
            self.async_write_ha_state()


class ESOReportInfoSensor(ESOEnergyReportSensor):
    """Expose a report metric directly on the meter device page."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = None

    def __init__(self, entry, subentry, metric, name, unit):
        super().__init__(entry, subentry, metric, name)
        self._attr_native_unit_of_measurement = unit


class ESOStoredBankSensor(RestoreSensor):
    """Stored-energy balance for one metering object."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:bank"

    def __init__(self, entry, subentry: ConfigSubentry, is_ignitis: bool) -> None:
        self._entry = entry
        self._attr_device_info = meter_device_info(entry, subentry)
        self._is_ignitis = is_ignitis
        self._obj_id: str = subentry.data[CONF_ID]
        self._obj_name: str = subentry.data.get(CONF_NAME, self._obj_id)
        storage_id = entry.runtime_data.object_ids[self._obj_id]
        self._attr_unique_id = f"{storage_id}_stored_bank"
        self._attr_translation_key = "stored_energy"
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Data arrives once a day after the scheduled import; survive
        # restarts on the previously reported balance.
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        if (state := await self.async_get_last_state()) is not None:
            self._attr_extra_state_attributes = {
                key: state.attributes[key]
                for key in ("month", "series")
                if key in state.attributes
            }
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_stored_updated(self._entry.entry_id),
                self._handle_update,
            )
        )
        self._handle_update()

    @callback
    def _handle_update(self) -> None:
        if self._is_ignitis:
            balance = self._entry.runtime_data.ignitis_balances.get(self._obj_id)
            if balance is not None:
                self._attr_native_value = balance
                self.async_write_ha_state()
            return

        series = self._entry.runtime_data.stored.get(self._obj_id)
        if not series:
            return
        now = dt_util.now()
        bank_year_start = f"{now.year if now.month >= 4 else now.year - 1}-04"
        current_month = now.strftime("%Y-%m")
        closed = {
            month: value
            for month, value in series.items()
            if bank_year_start <= month < current_month
        }
        if not closed:
            # April: current bank year has no closed month yet; the previous
            # bank year's balance is still the real one until ESO closes April.
            prev_start = f"{int(bank_year_start[:4]) - 1}-04"
            closed = {
                month: value
                for month, value in series.items()
                if prev_start <= month < bank_year_start
            }
        last_month = max(closed) if closed else None
        self._attr_native_value = closed[last_month] if last_month else None
        self._attr_extra_state_attributes = {
            "month": last_month,
            "series": series,
        }
        self.async_write_ha_state()


class ESOImportStatusSensor(RestoreSensor):
    """Report the account's most recent import outcome."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry, meter=None, *, primary=True) -> None:
        self._entry = entry
        self._attr_device_info = meter_device_info(entry, meter) if meter else account_device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_import_status"
        if not primary:
            self._attr_unique_id += f"_{meter.subentry_id}"
        self._attr_translation_key = "import_status"
        self._attr_native_value = "waiting"
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_native_value = last.state
            self._attr_extra_state_attributes = {
                key: last.attributes[key]
                for key in ("last_successful_import", "pending_dates", "last_failure", "retry_not_before", "next_energy_import", "next_eso_report")
                if key in last.attributes
            }
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_import_status(self._entry.entry_id), self._update_status
            )
        )
        self._update_status()

    @callback
    def _update_status(self) -> None:
        status = self._entry.runtime_data.import_status
        self._attr_native_value = status.get("outcome", self._attr_native_value)
        for key in ("last_successful_import", "pending_dates", "last_failure", "retry_not_before", "next_energy_import", "next_eso_report"):
            if key in status:
                self._attr_extra_state_attributes[key] = status[key]
        self.async_write_ha_state()


class ESONextRunSensor(SensorEntity):
    """Show the next scheduled task on the meter device."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry, meter, key, name):
        self._entry = entry
        self._key = key
        self._attr_translation_key = name.lower().replace(" ", "_")
        self._attr_device_info = meter_device_info(entry, meter)
        self._attr_unique_id = f"{entry.entry_id}_{meter.subentry_id}_{key}"

    @property
    def native_value(self):
        timestamp = self._entry.runtime_data.import_status.get(self._key)
        return dt_util.parse_datetime(timestamp) if timestamp else None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_import_status(self._entry.entry_id), self.async_write_ha_state
            )
        )
