import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from typing import TypedDict

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntry, SOURCE_IMPORT
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    CONF_ID,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_USERNAME,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_point_in_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    account_title,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATE_FROM,
    ATTR_DATE_TO,
    AUTH_TYPES,
    CONF_AUTH_TYPE,
    CONF_CONSUMED,
    CONF_COST,
    CONF_EXPORT_BALANCE,
    CONF_FIXED_PRICE,
    CONF_IMAP,
    CONF_IMAP_FOLDER,
    CONF_IMAP_HOST,
    CONF_IMAP_PORT,
    CONF_IMAP_SENDER,
    CONF_MANUAL_2FA,
    CONF_OBJECTS,
    CONF_PRICE_CURRENCY,
    CONF_PRICE_ENTITY,
    CONF_PROVIDER,
    CONF_RETURNED,
    DAILY_IMPORT_WINDOW_SECONDS,
    DAILY_IMPORT_WINDOW_START_HOUR,
    DAILY_IMPORT_WINDOW_START_MINUTE,
    DEFAULT_AUTH_TYPE,
    DEFAULT_IMAP_FOLDER,
    DEFAULT_IMAP_HOST,
    DEFAULT_IMAP_PORT,
    DEFAULT_IMAP_SENDER,
    DEFAULT_PRICE_CURRENCY,
    DEFAULT_PROVIDER,
    DOMAIN,
    INITIAL_IMPORTS_KEY,
    ENERGY_TYPE_MAP,
    EXPORT_BALANCE_KEY,
    IGNITIS_IMPORT_HOUR,
    IGNITIS_IMPORT_MINUTE,
    IGNITIS_MAX_PENDING_DAYS,
    IGNITIS_MAX_RETRIES,
    IGNITIS_RANGE_CHUNK_DAYS,
    IGNITIS_RETRY_DELAY_SECONDS,
    PROVIDER_ESO,
    PROVIDER_IGNITIS,
    PROVIDERS,
    RETRY_DELAY_SECONDS,
    SERVICE_IMPORT_NOW,
    SUBENTRY_TYPE_OBJECT,
    signal_stored_updated,
    signal_import_status,
)
from .eso_client import (
    ESOAuthError,
    ESOClient,
    ESOError,
    ESOManualCodeRequired,
    ESORateLimitError,
    session_filename,
)
from .identities import async_reserve_object_ids
from .ignitis_client import IgnitisClient
from .meter_time import METER_TIMEZONE, day_start, hourly_timestamps, utc_hour
from .readings import finite_reading

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "button"]
SERVICE_BACKFILL_COST = "backfill_cost"
IMPORT_LOCKS_KEY = f"{DOMAIN}.import_locks"
STATISTIC_OBJECT_ID = "statistic_object_id"



@dataclass
class ESORuntimeData:
    """Runtime data stored on the config entry."""

    client: ESOClient | IgnitisClient
    async_import: Callable[..., Awaitable[bool]]
    # Latest storage-bank series per object id: {"YYYY-MM": kWh at month end}
    stored: dict[str, dict[str, float]] = field(default_factory=dict)
    ignitis_balances: dict[str, float] = field(default_factory=dict)
    object_ids: dict[str, str] = field(default_factory=dict)
    latest_energy: dict[tuple[str, str], tuple[int, float]] = field(default_factory=dict)
    async_refresh_eso_details: Callable[[str], Awaitable[bool]] | None = None
    eso_details_refreshed: dict[str, datetime] = field(default_factory=dict)
    monthly_summaries: dict[str, dict] = field(default_factory=dict)
    energy_reports: dict[str, dict] = field(default_factory=dict)
    object_details: dict[str, dict] = field(default_factory=dict)
    import_status: dict = field(default_factory=dict)


@dataclass
class ImportResult:
    """Energy import outcome used by the scheduler and the recovery queue."""

    complete: bool
    can_recover: bool = True
    recovered_days: set[date] = field(default_factory=set)
    failure: str | None = None


type ESOConfigEntry = ConfigEntry[ESORuntimeData]

OBJECT_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME): cv.string,
        vol.Required(CONF_ID): cv.string,
        vol.Required(CONF_CONSUMED, default=True): cv.boolean,
        vol.Required(CONF_RETURNED, default=False): cv.boolean,
        vol.Optional(CONF_PRICE_ENTITY): cv.string,
        vol.Optional(CONF_PRICE_CURRENCY, default=DEFAULT_PRICE_CURRENCY): cv.string,
        vol.Optional(CONF_FIXED_PRICE): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Required(CONF_EXPORT_BALANCE, default=False): cv.boolean,
    }
)
IMAP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_IMAP_HOST, default=DEFAULT_IMAP_HOST): cv.string,
        vol.Required(CONF_IMAP_PORT, default=DEFAULT_IMAP_PORT): cv.port,
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Optional(CONF_IMAP_SENDER, default=DEFAULT_IMAP_SENDER): cv.string,
        vol.Optional(CONF_IMAP_FOLDER, default=DEFAULT_IMAP_FOLDER): cv.string,
    }
)
CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Optional(CONF_PROVIDER, default=DEFAULT_PROVIDER): vol.In(PROVIDERS),
                vol.Optional(CONF_AUTH_TYPE, default=DEFAULT_AUTH_TYPE): vol.In(
                    AUTH_TYPES
                ),
                vol.Required(CONF_OBJECTS): cv.ensure_list(OBJECT_SCHEMA),
                vol.Optional(CONF_IMAP): IMAP_SCHEMA,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

SERVICE_IMPORT_NOW_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_DATE_FROM): cv.date,
        vol.Optional(ATTR_DATE_TO): cv.date,
    }
)


def _next_import_time(now: datetime, provider: str) -> datetime:
    if provider == PROVIDER_IGNITIS:
        start = now.replace(
            hour=IGNITIS_IMPORT_HOUR,
            minute=IGNITIS_IMPORT_MINUTE,
            second=0,
            microsecond=0,
        )
        if now >= start:
            start += timedelta(days=1)
        return start

    start = now.replace(
        hour=DAILY_IMPORT_WINDOW_START_HOUR,
        minute=DAILY_IMPORT_WINDOW_START_MINUTE,
        second=0,
        microsecond=0,
    )
    if now >= start:
        start += timedelta(days=1)
    return start + timedelta(seconds=random.randint(0, DAILY_IMPORT_WINDOW_SECONDS))


def _missing_hours(dataset: dict, day: date, obj: dict) -> dict[str, int]:
    """Count missing real hours for each enabled series on this date."""
    expected = set(hourly_timestamps(day))
    # A count alone can mistake data from another day for complete coverage.
    return {
        series: len(expected.difference(dataset.get(ENERGY_TYPE_MAP[series], {})))
        for series in (CONF_CONSUMED, CONF_RETURNED)
        if obj.get(series) is not False
    }


def _missing_days(dataset: dict, first: date, last: date, obj: dict) -> list[date]:
    days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
    return [day for day in days if any(_missing_hours(dataset, day, obj).values())]


def _recovery_windows(days: set[date]) -> list[list[date]]:
    """Group contiguous pending days without exceeding the provider's window."""
    windows: list[list[date]] = []
    for day in sorted(days):
        if (
            not windows
            or len(windows[-1]) >= IGNITIS_RANGE_CHUNK_DAYS
            or day - windows[-1][-1] != timedelta(days=1)
        ):
            windows.append([])
        windows[-1].append(day)
    return windows


class IgnitisRecoveryData(TypedDict):
    pending_days: list[str]
    last_attempted_day: str | None


def _pending_days_store(
    hass: HomeAssistant, entry: ESOConfigEntry
) -> Store[IgnitisRecoveryData | list[str]]:
    return Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.pending_days")


def _parse_stored_day(raw_day: str | None) -> date | None:
    if raw_day is not None:
        try:
            return date.fromisoformat(raw_day)
        except (TypeError, ValueError):
            _LOGGER.warning("Ignoring an invalid date in the Ignitis recovery state")
    return None


async def _async_sync_recorder(hass: HomeAssistant) -> None:
    # The ordinary barrier can return when a write is already in flight and
    # the queue is empty. An explicit queue marker waits behind that write.
    done = asyncio.get_running_loop().create_future()
    get_instance(hass).queue_task(SynchronizeTask(done))
    await asyncio.wait_for(asyncio.shield(done), timeout=10)


def _entry_objects(entry: ESOConfigEntry) -> list[dict]:
    """Return the configured objects with IDs reserved for this loaded entry."""
    object_ids = entry.runtime_data.object_ids
    return [
        {**subentry.data, STATISTIC_OBJECT_ID: object_ids[object_id]}
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_OBJECT
        and (object_id := str(subentry.data[CONF_ID])) in object_ids
    ]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Import a legacy YAML configuration into a config entry."""
    from homeassistant.helpers.start import async_at_start

    from .otp_frontend import async_register_otp_frontend

    async_at_start(hass, async_register_otp_frontend)
    await async_register_otp_frontend(hass)

    if DOMAIN not in config:
        return True
    _LOGGER.warning(
        "Configuring the ESO integration via configuration.yaml is deprecated and will be removed in a future release."
        "Your existing YAML configuration has been imported into the UI; remove the `eso:` block from configuration.yaml."
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        "deprecated_yaml",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_yaml",
    )
    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data=dict(config[DOMAIN])
        )
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ESOConfigEntry) -> bool:
    """Set up ESO from a config entry."""
    provider = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)

    configured_time = entry.data.get("import_run_time")
    run_time = time.fromisoformat(configured_time) if configured_time else None
    import_interval = timedelta(days=entry.data.get("import_interval_days", 1))
    report_interval = timedelta(days=entry.data.get("report_interval_days", 7))
    username = entry.data[CONF_USERNAME]
    if entry.title == username:
        hass.config_entries.async_update_entry(entry, title=account_title(provider, username))

    if provider == PROVIDER_IGNITIS:
        client: ESOClient | IgnitisClient = IgnitisClient(
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            auth_type=entry.data.get(CONF_AUTH_TYPE, DEFAULT_AUTH_TYPE),
        )
    else:
        manual_2fa = entry.data.get(CONF_MANUAL_2FA, False)
        imap_config_data = entry.data.get(CONF_IMAP)
        if not manual_2fa and not imap_config_data:
            raise ConfigEntryAuthFailed(
                "Choose manual email codes or configure an IMAP mailbox for ESO."
            )

        imap_config = None
        if not manual_2fa:
            imap_config = {
                "host": imap_config_data[CONF_IMAP_HOST],
                "port": imap_config_data[CONF_IMAP_PORT],
                "username": imap_config_data[CONF_USERNAME],
                "password": imap_config_data[CONF_PASSWORD],
                "sender": imap_config_data.get(CONF_IMAP_SENDER, DEFAULT_IMAP_SENDER),
                "folder": imap_config_data.get(CONF_IMAP_FOLDER, DEFAULT_IMAP_FOLDER),
            }
        username = entry.data[CONF_USERNAME]

        client = ESOClient(
            username=username,
            password=entry.data[CONF_PASSWORD],
            imap_config=imap_config,
            session_file=hass.config.path(
                session_filename(username, manual_2fa=manual_2fa)
            ),
            manual_2fa=manual_2fa,
        )

    retry_delay = (
        IGNITIS_RETRY_DELAY_SECONDS
        if provider == PROVIDER_IGNITIS
        else RETRY_DELAY_SECONDS
    )
    max_retries = IGNITIS_MAX_RETRIES if provider == PROVIDER_IGNITIS else 1

    # Reloads create a new client, but an old executor call may still be
    # running. Keep the lock for the entry's lifetime across reloads.
    import_locks = hass.data.setdefault(IMPORT_LOCKS_KEY, {})
    import_lock = import_locks.setdefault(entry.entry_id, asyncio.Lock())
    unloaded = False
    retry_cancel = None
    retry_day: date | None = None
    retry_not_before = None
    pending_store = _pending_days_store(hass, entry) if provider == PROVIDER_IGNITIS else None
    pending_days: set[date] = set()
    last_attempted_day: date | None = None
    recovery_loaded = False

    async def async_load_pending_days() -> None:
        nonlocal pending_days, last_attempted_day, recovery_loaded
        if pending_store is None or recovery_loaded:
            return
        # Read under the import lock so reload cannot pick up state from
        # before the previous task's last Recorder or storage write.
        recovery = await pending_store.async_load()
        # Older installations stored only the list of missed dates.
        raw_pending = recovery if isinstance(recovery, list) else (recovery or {}).get("pending_days", [])
        pending_days = {day for value in raw_pending if (day := _parse_stored_day(value)) is not None}
        if isinstance(recovery, dict):
            last_attempted_day = _parse_stored_day(recovery.get("last_attempted_day"))
        if last_attempted_day is None:
            last_attempted_day = max(pending_days, default=None)
        recovery_loaded = True

    async def async_save_pending_days() -> None:
        if pending_store is not None and not unloaded:
            await pending_store.async_save({
                "pending_days": [day.isoformat() for day in sorted(pending_days)],
                "last_attempted_day": last_attempted_day.isoformat() if last_attempted_day else None,
            })

    async def async_track_ignitis_day(now: datetime) -> None:
        nonlocal last_attempted_day
        if pending_store is None:
            return
        target = now.astimezone(METER_TIMEZONE).date() - timedelta(days=1)
        if last_attempted_day is not None and target <= last_attempted_day:
            return
        # A stopped HA instance never creates a retry timer. Reconstruct the
        # unattempted dates from the durable cursor, keeping the recovery bound.
        first = target
        if last_attempted_day is not None:
            horizon = target - timedelta(days=IGNITIS_MAX_PENDING_DAYS - 1)
            first = max(last_attempted_day + timedelta(days=1), horizon)
        pending_days.update(
            first + timedelta(days=offset) for offset in range((target - first).days + 1)
        )
        last_attempted_day = target
        # Persist before the fetch so a restart mid-import also leaves a gap to recover.
        await async_save_pending_days()
        if first < target:
            _LOGGER.info(
                "[Ignitis %s] Queued %d unattempted days (%s to %s) for recovery",
                entry.entry_id, (target - first).days, first, target - timedelta(days=1),
            )

    async def async_queue_pending_day(day: date) -> None:
        if pending_store is None or unloaded or day in pending_days:
            return
        pending_days.add(day)
        await async_save_pending_days()

    def startup_is_early(now: datetime) -> bool:
        now = now.astimezone(METER_TIMEZONE)
        if run_time is not None:
            due = datetime.combine(now.date(), run_time, METER_TIMEZONE)
            return now.timestamp() < due.timestamp()
        if provider == PROVIDER_IGNITIS:
            due = now.replace(hour=IGNITIS_IMPORT_HOUR, minute=IGNITIS_IMPORT_MINUTE, second=0, microsecond=0)
        else:
            due = now.replace(
                hour=DAILY_IMPORT_WINDOW_START_HOUR, minute=DAILY_IMPORT_WINDOW_START_MINUTE,
                second=0, microsecond=0,
            ) + timedelta(seconds=DAILY_IMPORT_WINDOW_SECONDS)
        # Leave today's upcoming import to the scheduler.
        return now < due

    async def async_startup_import(event) -> None:
        now = dt_util.now().astimezone(METER_TIMEZONE)
        try:
            await async_import_generation(now, recover_pending=True, startup=True)
        except Exception:
            _LOGGER.exception("[%s %s] Startup catch-up failed", provider, entry.entry_id)

    async def async_import_generation(
        now: datetime,
        retry: int = 0,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        *,
        recover_pending: bool = False,
        startup: bool = False,
    ) -> bool:
        if unloaded or hass.is_stopping:
            return False
        # The task, rather than the service or timer awaiting it, owns the
        # lock. Canceling the waiter must not unlock a running executor job.
        task = hass.async_create_task(
            async_run_locked_import(now, retry, date_from, date_to, recover_pending, startup),
            f"{DOMAIN} import {entry.entry_id}",
        )
        return await asyncio.shield(task)

    def publish_import_status(result: ImportResult) -> None:
        if unloaded:
            return
        status = entry.runtime_data.import_status
        status.update(
            outcome="success" if result.complete else "incomplete",
            last_failure=result.failure,
        )
        if result.complete:
            status["last_successful_import"] = dt_util.utcnow().isoformat()
        if pending_store is not None:
            status["pending_dates"] = [day.isoformat() for day in sorted(pending_days)]
        async_dispatcher_send(hass, signal_import_status(entry.entry_id))

    async def async_run_locked_import(
        now: datetime,
        retry: int,
        date_from: datetime | None,
        date_to: datetime | None,
        recover_pending: bool,
        startup: bool,
    ) -> bool:
        # Login mutates the HTTP session and clears the dataset. Keep scheduled,
        # retry and manual jobs from sharing either object at the same time.
        async with import_lock:
            if retry_not_before is not None and dt_util.utcnow() < retry_not_before:
                _LOGGER.info("[%s %s] Import deferred until %s after throttling", provider, entry.entry_id, retry_not_before)
                return False
            if not unloaded and not hass.is_stopping:
                # External statistics are queued asynchronously. A new import
                # must read the previous import's committed sums as its anchor.
                try:
                    await _async_sync_recorder(hass)
                except TimeoutError:
                    _LOGGER.warning("[%s %s] Import deferred: Recorder did not respond", provider, entry.entry_id)
                    publish_import_status(ImportResult(False, failure="recorder_timeout"))
                    return False
                await async_load_pending_days()
                if startup and startup_is_early(now):
                    return True
                if startup:
                    day = now.astimezone(METER_TIMEZONE).date() - timedelta(days=1)
                    ids = {
                        _statistic_id(obj, metric)
                        for obj in _entry_objects(entry)
                        for metric in (CONF_CONSUMED, CONF_RETURNED)
                        if obj.get(metric)
                    }
                    expected = set(hourly_timestamps(day))
                    if not ids:
                        return True
                    rows = await get_instance(hass).async_add_executor_job(
                        statistics_during_period, hass, day_start(day),
                        day_start(day + timedelta(days=1)), ids, "hour", None, {"sum"},
                    )
                    if all(
                        expected.issubset(row["start"] for row in rows.get(stat_id, ())
                                          if row.get("sum") is not None)
                        for stat_id in ids
                    ) and not pending_days:
                        _LOGGER.debug("[%s %s] Startup catch-up skipped; statistics already present", provider, entry.entry_id)
                        return True
                    _LOGGER.info("[%s %s] Startup catch-up for %s", provider, entry.entry_id, day)
                if date_from is None and retry == 0:
                    await async_track_ignitis_day(now)
                try:
                    result = await _async_import_generation(now, retry, date_from, date_to)
                    if recover_pending and pending_days and result.can_recover:
                        try:
                            await async_recover_pending_days(now)
                        except Exception:
                            _LOGGER.exception("Could not process the Ignitis recovery queue")
                    update_report_schedule()
                    publish_import_status(result)
                    return result.complete
                except Exception:
                    publish_import_status(ImportResult(False, failure="import_error"))
                    if date_from is None:
                        await async_queue_pending_day(
                            now.astimezone(METER_TIMEZONE).date() - timedelta(days=1)
                        )
                    _LOGGER.exception("[%s %s] Import aborted", provider, entry.entry_id)
                    raise
        return False

    async def async_recover_pending_days(now: datetime) -> None:
        meter_day = now.astimezone(METER_TIMEZONE).date()
        cutoff = meter_day - timedelta(days=IGNITIS_MAX_PENDING_DAYS)
        yesterday = meter_day - timedelta(days=1)
        expired = {day for day in pending_days if day < cutoff}
        if expired:
            _LOGGER.warning("Ignitis recovery expired for %s", ", ".join(map(str, sorted(expired))))
            pending_days.difference_update(expired)
            await async_save_pending_days()
        # The just-completed daily import may have queued writes that
        # historical cumulative totals need to include.
        windows = _recovery_windows({day for day in pending_days if day < yesterday})
        if windows:
            await _async_sync_recorder(hass)
        for window in windows:
            if unloaded or hass.is_stopping:
                break
            start, end = window[0], window[-1]
            try:
                result = await _async_import_generation(
                    now, 0, day_start(start), day_start(end), recovery_days=set(window)
                )
                if result.recovered_days:
                    await _async_sync_recorder(hass)
                    pending_days.difference_update(result.recovered_days)
                    await async_save_pending_days()
                    _LOGGER.info(
                        "[Ignitis %s] Recovered %d day(s) in %s to %s",
                        entry.entry_id, len(result.recovered_days), start, end,
                    )
                if not result.can_recover:
                    break
            except Exception:
                _LOGGER.exception("Ignitis recovery failed for %s to %s", start, end)

    async def async_fetch_eso_details(object_id: str) -> bool:
        """Refresh optional portal data while the caller holds the import lock."""
        runtime = entry.runtime_data
        try:
            details = await hass.async_add_executor_job(client.fetch_object_details, object_id)
        except Exception as err:
            _LOGGER.debug("Could not read ESO object details (%s)", type(err).__name__)
            return False
        meter_number = details.pop("meter_number", None)
        if details:
            runtime.object_details[object_id] = details
            runtime.eso_details_refreshed[object_id] = dt_util.utcnow()
        if not meter_number:
            return False
        try:
            report = await hass.async_add_executor_job(client.fetch_energy_report, meter_number)
        except Exception as err:
            _LOGGER.debug("Could not read ESO energy report (%s)", type(err).__name__)
            # Retry at the next regular import, keeping the previous report visible.
            runtime.eso_details_refreshed.pop(object_id, None)
            return False
        if report:
            runtime.energy_reports[object_id] = {**report, "last_refreshed": dt_util.utcnow().isoformat()}
        elif object_id in runtime.energy_reports:
            runtime.eso_details_refreshed.pop(object_id, None)
        return bool(report)

    async def async_refresh_eso_details(object_id: str) -> bool:
        """Fetch details and report without importing statistics."""
        async with import_lock:
            if unloaded or hass.is_stopping:
                return False
            if retry_not_before is not None and dt_util.utcnow() < retry_not_before:
                return False
            try:
                await hass.async_add_executor_job(client.login)
            except ESOManualCodeRequired:
                entry.async_start_reauth(hass)
                return False
            except ESOError as err:
                _LOGGER.debug("Could not sign in to refresh ESO details (%s)", type(err).__name__)
                return False
            updated = await async_fetch_eso_details(object_id)
            if not unloaded:
                update_report_schedule()
            return updated

    async def _async_import_generation(
        now: datetime,
        retry: int = 0,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        *,
        recovery_days: set[date] | None = None,
    ) -> ImportResult:
        nonlocal retry_cancel, retry_day, retry_not_before
        if unloaded or hass.is_stopping:
            return ImportResult(False, can_recover=False)
        objects = _entry_objects(entry)
        target_day = now.astimezone(METER_TIMEZONE).date() - timedelta(days=1)
        check_day = target_day if date_from is None else None
        recovered = set(recovery_days or ())
        missing_price_hours = 0
        account = f"{provider} {entry.entry_id}"
        failed = False
        awaiting_ignitis_readings = False
        auth_failed = False
        rate_limited = False
        provider_delay = None
        can_recover = True
        if recovery_days is None:
            try:
                _LOGGER.debug("[%s] Authenticating before import", account)
                await hass.async_add_executor_job(client.login)
            except ESOManualCodeRequired:
                _LOGGER.info("[%s] Session expired. Enter a fresh code in Home Assistant.", account)
                entry.async_start_reauth(hass)
                return ImportResult(False, can_recover=False, failure="reauthentication_required")
            except ESOAuthError as err:
                _LOGGER.error("[%s] Authentication failed: %s", account, err)
                entry.async_start_reauth(hass)
                auth_failed = True
            except ESORateLimitError as err:
                _LOGGER.warning("[%s] Login rate limited: %s", account, err)
                rate_limited = True
                provider_delay = err.retry_after
            except ESOError as err:
                _LOGGER.warning("[%s] Login failed: %s", account, err)
                failed = True
            except Exception:
                _LOGGER.exception("[%s] Unexpected login failure", account)
                failed = True
            can_recover = not (failed or auth_failed or rate_limited)
        # The daily import and recovery share the authenticated session under
        # the same entry lock. Failed login must never leave a token in use.
        for obj in objects if can_recover else []:
            recorded = {}
            if recovery_days:
                recorded = await _async_read_energy(hass, obj, min(recovery_days), max(recovery_days))
                missing_days = set(_missing_days(recorded, min(recovery_days), max(recovery_days), obj))
                targets = recovery_days & missing_days
                if not targets:
                    _LOGGER.debug("[%s] Object %s: recovery window already complete", account, obj[CONF_ID])
                    continue

            _LOGGER.debug("[%s] Fetching object %s", account, obj[CONF_ID])
            try:
                if recovery_days:
                    fetched = {key: {} for key in ENERGY_TYPE_MAP.values()}
                    for window in _recovery_windows(targets):
                        await hass.async_add_executor_job(
                            client.fetch_dataset_range, obj[CONF_ID],
                            day_start(window[0]), day_start(window[-1]),
                        )
                        for key, series in fetched.items():
                            series.update((client.get_dataset(obj[CONF_ID]) or {}).get(key, {}))
                elif date_from is not None:
                    await hass.async_add_executor_job(
                        client.fetch_dataset_range,
                        obj[CONF_ID],
                        date_from,
                        date_to or now.astimezone(METER_TIMEZONE),
                    )
                else:
                    await hass.async_add_executor_job(client.fetch_dataset, obj[CONF_ID], now.astimezone(METER_TIMEZONE))
            except ESOManualCodeRequired:
                entry.async_start_reauth(hass)
                return ImportResult(False, can_recover=False, failure="reauthentication_required")
            except ESOAuthError as err:
                _LOGGER.error("[%s] Object %s: authentication failed (%s)", account, obj[CONF_ID], err)
                entry.async_start_reauth(hass)
                auth_failed = True
                break
            except ESORateLimitError as err:
                _LOGGER.warning("[%s] Data requests rate limited: %s", account, err)
                rate_limited = True
                provider_delay = err.retry_after
                break
            except ESOError as err:
                _LOGGER.warning("[%s] Object %s: fetch failed (%s)", account, obj[CONF_ID], err)
                failed = True
                recovered.clear()
                continue
            except Exception:
                _LOGGER.exception("[%s] Object %s: unexpected fetch failure", account, obj[CONF_ID])
                failed = True
                recovered.clear()
                continue
            if unloaded or hass.is_stopping:
                return ImportResult(False, can_recover=False)
            dataset = fetched if recovery_days else client.get_dataset(obj[CONF_ID])
            if (
                provider == PROVIDER_IGNITIS
                and date_from is None
                and dataset
                and (obj.get(CONF_RETURNED) or obj.get(CONF_EXPORT_BALANCE))
            ):
                balance = dataset.get(EXPORT_BALANCE_KEY)
                if balance is not None:
                    entry.runtime_data.ignitis_balances[obj[CONF_ID]] = balance
                    async_dispatcher_send(hass, signal_stored_updated(entry.entry_id))
            dataset = dataset or {}
            if check_day is not None:
                missing = _missing_hours(dataset, check_day, obj)
                if any(missing.values()):
                    _LOGGER.warning(
                        "[%s] Object %s: incomplete %s (%s)",
                        account, obj[CONF_ID], check_day,
                        ", ".join(f"{series}: {hours} missing hours" for series, hours in missing.items() if hours),
                    )
                    if provider == PROVIDER_IGNITIS:
                        awaiting_ignitis_readings = True
                        continue
                    failed = True
            elif date_from is not None:
                # Providers may legitimately publish only part of today.
                last_closed = min((date_to or now.astimezone(METER_TIMEZONE)).date(), target_day)
                coverage = dataset
                if recovery_days:
                    coverage = {
                        key: {**recorded.get(key, {}), **dataset.get(key, {})}
                        for key in ENERGY_TYPE_MAP.values()
                    }
                gaps = _missing_days(coverage, date_from.date(), last_closed, obj)
                if recovery_days is not None:
                    recovered.difference_update(gaps)
                    complete_for_object = recovery_days.difference(gaps)
                    # Only queue complete days per object during automatic
                    # recovery. Missing days stay pending for a later run.
                    dataset = {
                        key: {
                            ts: value
                            for ts, value in dataset.get(key, {}).items()
                            if ts not in recorded.get(key, {})
                            and datetime.fromtimestamp(ts, METER_TIMEZONE).date() in complete_for_object
                        }
                        for key in ENERGY_TYPE_MAP.values()
                    }
                if gaps:
                    failed = True
                    _LOGGER.warning(
                        "[%s] Object %s: backfill incomplete on %d days (%s to %s)",
                        account, obj[CONF_ID], len(gaps), gaps[0], gaps[-1],
                    )
            if date_from is not None and not any(dataset.get(key) for key in ENERGY_TYPE_MAP.values()):
                failed = True
                _LOGGER.warning("[%s] Object %s: no hourly data to backfill", account, obj[CONF_ID])
                continue
            repair_following = date_from is not None or retry > 0
            await async_insert_statistics(hass, obj, dataset, repair_following=repair_following)
            for metric, key in ENERGY_TYPE_MAP.items():
                readings = dataset.get(key)
                if obj.get(metric) and readings:
                    timestamp = max(readings)
                    cache_key = (obj[CONF_ID], metric)
                    previous = entry.runtime_data.latest_energy.get(cache_key)
                    if previous is None or timestamp >= previous[0]:
                        entry.runtime_data.latest_energy[cache_key] = (
                            timestamp, readings[timestamp]
                        )
            if obj.get(CONF_PRICE_ENTITY):
                missing_price_hours += await async_insert_cost_statistics(
                    hass, obj, dataset, repair_following=repair_following
                )
            elif obj.get(CONF_FIXED_PRICE) is not None:
                await async_insert_fixed_price_cost_statistics(
                    hass, obj, dataset, repair_following=repair_following
                )
            # Providers report the balance as it stands now, with no history, so
            # a backfill must not record it: it would land at the end of the
            # requested range and claim today's balance for that past hour.
            if obj.get(CONF_EXPORT_BALANCE) and date_from is None:
                await async_insert_export_balance_statistics(hass, obj, dataset)
            if isinstance(client, ESOClient) and date_from is None:
                object_id = obj[CONF_ID]
                try:
                    summary = await hass.async_add_executor_job(
                        client.fetch_monthly_summary, object_id
                    )
                except Exception as err:
                    _LOGGER.debug("Could not read ESO monthly summary (%s)", type(err).__name__)
                else:
                    if summary:
                        summary["period"] = now.astimezone(METER_TIMEZONE).strftime("%Y-%m")
                        entry.runtime_data.monthly_summaries[object_id] = summary
                refreshed = entry.runtime_data.eso_details_refreshed.get(object_id)
                if refreshed is None or dt_util.utcnow() - refreshed >= report_interval:
                    await async_fetch_eso_details(object_id)
            # Storage bank is an ESO portal feature; IgnitisClient has no fetch_stored
            if obj.get(CONF_RETURNED) and hasattr(client, "fetch_stored"):
                try:
                    stored = await hass.async_add_executor_job(
                        client.fetch_stored, obj[CONF_ID]
                    )
                except ESOManualCodeRequired:
                    entry.async_start_reauth(hass)
                    return ImportResult(False, can_recover=False, failure="reauthentication_required")
                except Exception as err:  # noqa: BLE001
                    failed = True
                    _LOGGER.warning(
                        "[%s] Object %s: stored-energy request failed (%s)",
                        account, obj[CONF_ID], type(err).__name__,
                    )
                else:
                    if stored:
                        entry.runtime_data.stored[obj[CONF_ID]] = stored
                        async_dispatcher_send(
                            hass, signal_stored_updated(entry.entry_id)
                        )
            _LOGGER.debug(
                "[%s] Object %s: processed %d consumption / %d export hours",
                account, obj[CONF_ID],
                len(dataset.get(ENERGY_TYPE_MAP[CONF_CONSUMED], {})),
                len(dataset.get(ENERGY_TYPE_MAP[CONF_RETURNED], {})),
            )
        if rate_limited and provider_delay is not None:
            now_utc = dt_util.utcnow()
            seconds = min(max(retry_delay, provider_delay), (datetime.max.replace(tzinfo=now_utc.tzinfo) - now_utc).total_seconds() - 1)
            retry_not_before = now_utc + timedelta(seconds=seconds)
            entry.runtime_data.import_status["retry_not_before"] = retry_not_before.isoformat()
            _LOGGER.warning("[%s] Provider cooldown until %s", account, retry_not_before.isoformat())
        elif retry_not_before is not None and dt_util.utcnow() >= retry_not_before:
            retry_not_before = None
            entry.runtime_data.import_status["retry_not_before"] = None
        if auth_failed or rate_limited:
            if retry_cancel:
                retry_cancel()
                retry_cancel = None
        if auth_failed or rate_limited or not objects:
            recovered.clear()
        can_recover = can_recover and not (auth_failed or rate_limited)
        complete = not (failed or auth_failed or rate_limited or awaiting_ignitis_readings)
        failure = None
        if auth_failed:
            failure = "authentication"
        elif rate_limited:
            failure = "rate_limited"
        elif not can_recover:
            failure = "login_failed"
        elif failed or awaiting_ignitis_readings:
            failure = "incomplete_data"
        result = ImportResult(complete, can_recover, recovered, failure)
        if unloaded or hass.is_stopping:
            return ImportResult(False, can_recover=False)
        log_result = _LOGGER.info if complete else _LOGGER.warning
        log_result(
            "[%s] %s %s",
            account,
            "Import" if date_from is None else "Backfill",
            "completed" if complete else "failed or incomplete",
        )
        if missing_price_hours:
            _LOGGER.warning(
                "[%s] Cost history incomplete: prices unavailable for %d meter-hour(s)",
                account, missing_price_hours,
            )
        if date_from is not None:
            return result

        if not complete:
            await async_queue_pending_day(target_day)
        if complete:
            if retry_cancel:
                retry_cancel()
                retry_cancel = None
            if target_day in pending_days:
                await _async_sync_recorder(hass)
                pending_days.discard(target_day)
                await async_save_pending_days()
        elif provider == PROVIDER_IGNITIS and retry_cancel and retry_day == target_day:
            _LOGGER.debug("[%s] Keeping the existing retry for %s", account, target_day)
        elif not auth_failed and (not rate_limited or provider_delay is not None) and retry < max_retries:
            delay = seconds if rate_limited else retry_delay
            retry_at = dt_util.utcnow() + timedelta(seconds=delay)
            _LOGGER.warning(
                "[%s] Retrying %s at %s (retry %d/%d)",
                account, target_day, retry_at.isoformat(), retry + 1, max_retries,
            )

            async def _retry(_now: datetime) -> None:
                nonlocal retry_cancel
                retry_cancel = None
                await async_import_generation(now, retry=retry + 1)

            # A manual refresh may supersede an existing retry timer.
            if retry_cancel:
                retry_cancel()
            retry_day = target_day
            retry_cancel = async_call_later(hass, delay, _retry)
        elif pending_store is not None:
            _LOGGER.warning("[%s] Retained %s in the recovery queue", account, target_day)
        elif not auth_failed and not rate_limited:
            _LOGGER.error("[%s] Import for %s remains incomplete after retries", account, target_day)
        if (
            awaiting_ignitis_readings and not failed
            and result.failure == "incomplete_data"
            and retry_cancel and retry_day == target_day
        ):
            result.failure = "awaiting_provider_data"
        return result

    daily_import_cancel = None

    def update_report_schedule() -> None:
        runtime = entry.runtime_data
        next_run = dt_util.parse_datetime(runtime.import_status["next_energy_import"])
        assert next_run is not None
        if provider == PROVIDER_ESO:
            report_runs = []
            for object_id in runtime.object_ids:
                due = runtime.eso_details_refreshed.get(object_id)
                scheduled = next_run
                if due is not None:
                    while scheduled < due + report_interval:
                        scheduled += import_interval
                report_runs.append(scheduled)
            if report_runs:
                runtime.import_status["next_eso_report"] = min(report_runs).isoformat()
        async_dispatcher_send(hass, signal_import_status(entry.entry_id))

    def schedule_daily_import(now: datetime, *, recurring: bool = False) -> None:
        nonlocal daily_import_cancel
        if daily_import_cancel:
            daily_import_cancel()
        if run_time is None:
            next_run = _next_import_time(now, provider)
            if recurring:
                next_run += import_interval - timedelta(days=1)
        else:
            local_now = now.astimezone(METER_TIMEZONE)
            day = local_now.date() + (import_interval if recurring else timedelta())
            next_run = datetime.combine(day, run_time, METER_TIMEZONE)
            if next_run.timestamp() <= now.timestamp():
                next_run = datetime.combine(day + timedelta(days=1), run_time, METER_TIMEZONE)
            # Normalize a wall time that falls in the spring DST gap.
            next_run = datetime.fromtimestamp(next_run.timestamp(), METER_TIMEZONE)
        runtime = entry.runtime_data
        runtime.import_status["next_energy_import"] = next_run.isoformat()
        update_report_schedule()
        daily_import_cancel = async_track_point_in_time(
            hass,
            async_run_scheduled_import,
            next_run,
        )
        _LOGGER.info("[%s %s] Next import at %s", provider, entry.entry_id, next_run.isoformat())

    async def async_run_scheduled_import(now: datetime) -> None:
        nonlocal daily_import_cancel
        daily_import_cancel = None
        try:
            await async_import_generation(now, recover_pending=True)
        finally:
            # A Recorder or provider error must not leave the account with no
            # next run. Use the current time in case a long job crossed a day.
            if not unloaded and not hass.is_stopping:
                schedule_daily_import(dt_util.now(), recurring=True)

    def cancel_daily_import() -> None:
        nonlocal unloaded
        unloaded = True
        if daily_import_cancel:
            daily_import_cancel()
        if retry_cancel:
            retry_cancel()

    object_ids = await async_reserve_object_ids(hass, entry)
    entry.runtime_data = ESORuntimeData(
        client=client,
        async_import=async_import_generation,
        async_refresh_eso_details=async_refresh_eso_details if provider == PROVIDER_ESO else None,
        object_ids=object_ids,
    )
    schedule_daily_import(dt_util.now())
    entry.async_on_unload(cancel_daily_import)
    if not hass.is_running:
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, async_startup_import)
        )
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    initial_imports = hass.data.get(INITIAL_IMPORTS_KEY, set())
    if entry.unique_id in initial_imports:
        initial_imports.discard(entry.unique_id)

        async def async_initial_import() -> None:
            _LOGGER.info("[%s %s] Starting first import", provider, entry.entry_id)
            try:
                await async_import_generation(dt_util.now())
            except Exception:
                _LOGGER.exception("[%s %s] First import failed", provider, entry.entry_id)

        entry.async_create_background_task(hass, async_initial_import(), f"{DOMAIN} first import")
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services once."""
    if hass.services.has_service(DOMAIN, SERVICE_IMPORT_NOW):
        return

    async def async_handle_import_now(call: ServiceCall) -> None:
        entries: list[ESOConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
        by_id = {entry.entry_id: entry for entry in entries}
        entry_ids = call.data.get(ATTR_CONFIG_ENTRY_ID)
        if entry_ids:
            unknown = [eid for eid in entry_ids if eid not in by_id]
            if unknown:
                raise ServiceValidationError(
                    f"Unknown config entry id(s): {', '.join(unknown)}"
                )
            target_entries = [by_id[eid] for eid in entry_ids]
        else:
            target_entries = entries
        if not target_entries:
            raise ServiceValidationError("No energy provider accounts are configured")
        date_from = call.data.get(ATTR_DATE_FROM)
        date_to = call.data.get(ATTR_DATE_TO)
        if date_to and not date_from:
            raise ServiceValidationError("date_to requires date_from")
        if date_from and date_to and date_from > date_to:
            raise ServiceValidationError("date_from must not be after date_to")
        kwargs = {}
        if date_from:
            kwargs = {
                "date_from": day_start(date_from),
                "date_to": day_start(date_to) if date_to else None,
            }
        _LOGGER.info("On-demand import requested for %d account(s)", len(target_entries))
        failed_entries = []
        for entry in target_entries:
            if not await entry.runtime_data.async_import(dt_util.now(), **kwargs):
                failed_entries.append(entry.entry_id)
        if failed_entries:
            raise ServiceValidationError(
                f"Import failed or was incomplete for {len(failed_entries)} account(s). "
                "See the ESO integration logs for details."
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_NOW,
        async_handle_import_now,
        schema=SERVICE_IMPORT_NOW_SCHEMA,
    )


    async def async_handle_backfill_cost(call: ServiceCall) -> None:
        first, last = call.data[ATTR_DATE_FROM], call.data[ATTR_DATE_TO]
        if first > last:
            raise ServiceValidationError("date_from must not be after date_to")
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        requested = set(call.data.get(ATTR_CONFIG_ENTRY_ID, ()))
        if requested - {entry.entry_id for entry in entries}:
            raise ServiceValidationError("One or more requested energy accounts are not loaded")
        missing = 0
        found = False
        locks = hass.data.setdefault(IMPORT_LOCKS_KEY, {})
        for entry in entries:
            if requested and entry.entry_id not in requested:
                continue
            async with locks.setdefault(entry.entry_id, asyncio.Lock()):
                if entry not in hass.config_entries.async_loaded_entries(DOMAIN):
                    continue
                await _async_sync_recorder(hass)
                for obj in _entry_objects(entry):
                    if not obj.get(CONF_PRICE_ENTITY) or not obj.get(CONF_CONSUMED):
                        continue
                    found = True
                    energy = await _async_read_energy(hass, obj, first, last)
                    key = ENERGY_TYPE_MAP[CONF_CONSUMED]
                    stat_id = _statistic_id(obj, CONF_COST)
                    rows = await get_instance(hass).async_add_executor_job(
                        statistics_during_period, hass, day_start(first),
                        day_start(last + timedelta(days=1)), {stat_id}, "hour", None, {"state"},
                    )
                    existing = {
                        row["start"] for row in rows.get(stat_id, ())
                        if finite_reading(row.get("state")) is not None
                    }
                    gaps = {ts: kwh for ts, kwh in energy.get(key, {}).items() if ts not in existing}
                    missing += await async_insert_cost_statistics(
                        hass, obj, {key: gaps}, repair_following=True
                    )
                await _async_sync_recorder(hass)
        if not found:
            raise ServiceValidationError("No loaded meters track hourly prices")
        if missing:
            _LOGGER.warning("Cost backfill %s through %s: %d meter-hour(s) still lack prices", first, last, missing)
        else:
            _LOGGER.info("Cost backfill complete for %s through %s", first, last)

    hass.services.async_register(
        DOMAIN, SERVICE_BACKFILL_COST, async_handle_backfill_cost,
        schema=vol.Schema({
            vol.Optional(ATTR_CONFIG_ENTRY_ID): vol.All(cv.ensure_list, [cv.string]),
            vol.Required(ATTR_DATE_FROM): cv.date,
            vol.Required(ATTR_DATE_TO): cv.date,
        }),
    )


async def async_unload_entry(hass: HomeAssistant, entry: ESOConfigEntry) -> bool:
    """Unload a config entry (scheduling is torn down via async_on_unload)."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    remaining = [
        other
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    if not remaining:
        for service in (SERVICE_IMPORT_NOW, SERVICE_BACKFILL_COST):
            if hass.services.has_service(DOMAIN, service):
                hass.services.async_remove(DOMAIN, service)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ESOConfigEntry) -> None:
    """Remove the stored account state when an entry is deleted."""
    import_locks = hass.data.setdefault(IMPORT_LOCKS_KEY, {})
    async with import_locks.setdefault(entry.entry_id, asyncio.Lock()):
        provider = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
        if provider == PROVIDER_IGNITIS:
            await _pending_days_store(hass, entry).async_remove()
        elif provider == PROVIDER_ESO:
            for manual_2fa in (False, True):
                filename = session_filename(entry.data[CONF_USERNAME], manual_2fa=manual_2fa)
                path = Path(hass.config.path(filename))
                await hass.async_add_executor_job(path.unlink, True)
    import_locks.pop(entry.entry_id, None)


async def async_reload_entry(hass: HomeAssistant, entry: ESOConfigEntry) -> None:
    """Reload the config entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)


def _statistic_id(obj: dict, metric: str) -> str:
    return f"{DOMAIN}:energy_{metric}_{obj[STATISTIC_OBJECT_ID]}"


async def _async_read_energy(hass, obj, first, last) -> dict:
    ids = {
        _statistic_id(obj, metric): key
        for metric, key in ENERGY_TYPE_MAP.items()
        if obj.get(metric)
    }
    if not ids:
        return {}
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, day_start(first), day_start(last + timedelta(days=1)),
        set(ids), "hour", None, {"state"},
    )
    return {
        key: {
            row["start"]: amount
            for row in rows.get(stat_id, ())
            if (amount := finite_reading(row.get("state"))) is not None
        }
        for stat_id, key in ids.items()
    }


async def async_insert_statistics(
    hass: HomeAssistant,
    obj: dict,
    dataset: dict,
    *,
    repair_following: bool = False,
) -> None:
    for data_type in [CONF_CONSUMED, CONF_RETURNED]:
        if obj.get(data_type) is False:
            continue
        statistic_id = _statistic_id(obj, data_type)
        mapped_consumption_type = ENERGY_TYPE_MAP[data_type]
        generation_data = dataset.get(mapped_consumption_type)
        if not generation_data:
            continue
        metadata = StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"{obj[CONF_NAME]} ({data_type})",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            unit_class="energy",
        )
        statistics = await _async_get_statistics(
            hass, metadata, generation_data, repair_following=repair_following
        )
        if statistics:
            _LOGGER.debug("Queuing %d rows for %s", len(statistics), statistic_id)
            async_add_external_statistics(hass, metadata, statistics)


async def _async_get_statistics(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    generation_data: dict,
    *,
    repair_following: bool = False,
) -> list[StatisticData]:
    if not generation_data:
        return []
    start = utc_hour(min(generation_data))
    if repair_following:
        statistic_id = metadata["statistic_id"]
        recorder = get_instance(hass)
        end = utc_hour(max(generation_data)) + timedelta(hours=1)
        recorded = await recorder.async_add_executor_job(
            statistics_during_period, hass, start, end, {statistic_id}, "hour", None, {"state"}
        )
        rows = recorded.get(statistic_id, [])
        old_amounts = {row["start"]: finite_reading(row.get("state")) for row in rows}
        first_change = min(
            (ts for ts, amount in generation_data.items() if old_amounts.get(ts) != amount),
            default=None,
        )
        if first_change is None:
            return []

        start = utc_hour(first_change)
        generation_data = {
            ts: amount for ts, amount in generation_data.items() if ts >= first_change
        }
        following = await recorder.async_add_executor_job(
            statistics_during_period, hass, end, None, {statistic_id}, "hour", None, {"state"}
        )
        for row in rows + following.get(statistic_id, []):
            ts = row["start"]
            if ts < first_change or ts in generation_data:
                continue
            if (value := finite_reading(row.get("state"))) is None:
                # The original hourly amount is necessary to preserve the total.
                raise ValueError(f"Cannot rebuild {statistic_id}: missing state at {utc_hour(ts)}")
            generation_data[ts] = value

    sum_ = await get_previous_sum(hass, metadata, start)
    statistics: list[StatisticData] = []
    for ts, amount in sorted(generation_data.items()):
        sum_ += amount
        if not isfinite(sum_):
            raise ValueError(f"Non-finite cumulative total for {metadata['statistic_id']} at {utc_hour(ts)}")
        statistics.append(StatisticData(start=utc_hour(ts), state=amount, sum=sum_))
    return statistics


async def get_previous_sum(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    date: datetime,
) -> float:
    # Look back far enough to survive multi-day fetch failures and take the most
    # recent point before `date`. A 1-hour lookup silently resets the cumulative
    # sum to 0 whenever a gap appears, which corrupts the long-term statistics.
    statistic_id = metadata["statistic_id"]
    start = date - timedelta(days=60)
    end = date
    _LOGGER.debug(
        "Looking history sum for %s for %s between %s and %s",
        statistic_id,
        date,
        start,
        end,
    )
    stat = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    rows = stat.get(statistic_id, [])
    if not rows:
        older = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            utc_hour(0),
            start,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = older.get(statistic_id, [])
    if not rows:
        _LOGGER.debug("No history sum found")
        return 0.0
    if (sum_ := finite_reading(rows[-1].get("sum"))) is None:
        raise ValueError(
            f"Cannot extend {statistic_id}: previous sum is invalid. "
            "Backfill starting at or before the affected hour."
        )
    return sum_


async def async_insert_cost_statistics(
    hass: HomeAssistant,
    obj: dict,
    consumption_dataset: dict,
    *,
    repair_following: bool = False,
) -> int:
    """Import priced hours and return the number without a price."""
    if obj.get(CONF_CONSUMED) is False:
        return 0
    series = consumption_dataset.get(ENERGY_TYPE_MAP[CONF_CONSUMED])
    if not series:
        return 0
    start_time = utc_hour(min(series))
    # Recorder excludes its end boundary. Include the final meter hour.
    end_time = utc_hour(max(series)) + timedelta(hours=1)
    prices = await _async_generate_price_dict(hass, obj, start_time, end_time)
    priced_series = {ts: kwh for ts, kwh in series.items() if ts in prices}
    missing = len(series) - len(priced_series)
    if missing:
        _LOGGER.debug(
            "Skipped %d unpriced cost hours for %s using %s",
            missing, obj[CONF_NAME], obj[CONF_PRICE_ENTITY],
        )
    if not priced_series:
        return missing

    await _async_insert_cost_series(
        hass,
        obj,
        _statistic_id(obj, CONF_COST),
        f"{obj[CONF_NAME]} ({CONF_COST})",
        priced_series,
        prices.__getitem__,
        repair_following=repair_following,
    )
    return missing


async def async_insert_fixed_price_cost_statistics(
    hass: HomeAssistant,
    obj: dict,
    consumption_dataset: dict,
    *,
    repair_following: bool = False,
) -> None:
    fixed_price = obj.get(CONF_FIXED_PRICE)
    if fixed_price is None:
        return

    def price_for(ts: float) -> float:
        return fixed_price

    for data_type in [CONF_CONSUMED, CONF_RETURNED]:
        if obj.get(data_type) is False:
            continue
        series = consumption_dataset.get(ENERGY_TYPE_MAP[data_type])
        if not series:
            continue
        await _async_insert_cost_series(
            hass,
            obj,
            _statistic_id(obj, f"{CONF_COST}_{data_type}"),
            f"{obj[CONF_NAME]} {data_type} ({CONF_COST})",
            series,
            price_for,
            repair_following=repair_following,
        )


async def _async_insert_cost_series(
    hass: HomeAssistant,
    obj: dict,
    statistic_id: str,
    name: str,
    series: dict,
    price_for: Callable[[float], float],
    *,
    repair_following: bool,
) -> None:
    cost_metadata = StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_of_measurement=obj.get(CONF_PRICE_CURRENCY, DEFAULT_PRICE_CURRENCY),
        unit_class=None,
    )
    costs = {ts: round(kwh * price_for(ts), 5) for ts, kwh in series.items()}
    cost_stats = await _async_get_statistics(
        hass, cost_metadata, costs, repair_following=repair_following
    )
    if cost_stats:
        _LOGGER.debug("Queuing %d cost rows for %s", len(cost_stats), statistic_id)
        async_add_external_statistics(hass, cost_metadata, cost_stats)


async def async_insert_export_balance_statistics(
    hass: HomeAssistant,
    obj: dict,
    consumption_dataset: dict,
) -> None:
    balance = consumption_dataset.get(EXPORT_BALANCE_KEY) if consumption_dataset else None
    if balance is None:
        _LOGGER.warning("Received empty export balance data for %s", obj[CONF_NAME])
        return
    statistic_id = _statistic_id(obj, CONF_EXPORT_BALANCE)
    metadata = StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=f"{obj[CONF_NAME]} ({CONF_EXPORT_BALANCE})",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
    )
    timestamps = list(consumption_dataset.get(ENERGY_TYPE_MAP[CONF_CONSUMED], {}))
    timestamps += list(consumption_dataset.get(ENERGY_TYPE_MAP[CONF_RETURNED], {}))
    if timestamps:
        start = utc_hour(max(timestamps))
    else:
        start = dt_util.utcnow().replace(
            minute=0, second=0, microsecond=0
        ) - timedelta(hours=1)
    statistics = [StatisticData(start=start, state=balance, sum=balance)]
    _LOGGER.debug("Queuing export balance for %s at %s", statistic_id, start)
    async_add_external_statistics(hass, metadata, statistics)


async def _async_generate_price_dict(
    hass: HomeAssistant,
    obj: dict,
    time_from: datetime,
    time_to: datetime,
) -> dict:
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        time_from,
        time_to,
        {obj[CONF_PRICE_ENTITY]},
        "hour",
        None,
        {"state", "mean"},
    )
    price_stats = stats.get(obj[CONF_PRICE_ENTITY])
    if price_stats is None:
        _LOGGER.warning(
            "No price statistics for %s between %s and %s",
            obj[CONF_PRICE_ENTITY],
            time_from.isoformat(),
            time_to.isoformat(),
        )
        return {}
    _LOGGER.debug(
        "Retrieving price statistics for %s between %s and %s: %s",
        obj[CONF_PRICE_ENTITY],
        time_from,
        time_to,
        price_stats,
    )
    prices = {}
    for rec in price_stats:
        # Total-class sources can expose state; measurement sensors may only
        # expose an hourly mean. A numeric zero is a real tariff.
        for field_name in ("state", "mean"):
            value = rec.get(field_name)
            if value is not None and isfinite(value):
                prices[rec["start"]] = value
                break
    return prices
