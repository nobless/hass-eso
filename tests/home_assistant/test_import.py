"""Integration tests with synthetic provider readings and a real test Recorder."""

import asyncio
from datetime import date, datetime, timedelta
from threading import Event
from unittest.mock import Mock

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from pytest_homeassistant.common import MockConfigEntry

from custom_components import eso
from custom_components.eso.eso_client import ESOAuthError, ESORateLimitError
from custom_components.eso.meter_time import METER_TIMEZONE, day_start, hourly_timestamps

OBJECT = {
    "id": "100001",
    "name": "Fixture meter",
    "statistic_object_id": "100001",
    "consumed": True,
    "returned": False,
}


@pytest.mark.parametrize(("day", "hours"), [(date(2025, 3, 30), 23), (date(2025, 10, 26), 25)])
def test_meter_day_completeness_follows_dst(day, hours):
    timestamps = list(hourly_timestamps(day))
    assert len(timestamps) == hours
    dataset = {"P+": {ts: 1.0 for ts in timestamps}}
    assert eso._missing_hours(dataset, day, OBJECT) == {"consumed": 0}
    dataset["P+"].pop(timestamps[0])
    assert eso._missing_hours(dataset, day, OBJECT) == {"consumed": 1}


async def test_repeated_backfill_only_rewrites_changed_tail(recorder_mock, hass, monkeypatch):
    first = day_start(datetime.now(METER_TIMEZONE).date() - timedelta(days=3)).timestamp()
    second, third = first + 3600, first + 7200
    original = {"P+": {first: 1.0, second: 2.0, third: 3.0}}
    enqueue = Mock(wraps=eso.async_add_external_statistics)
    monkeypatch.setattr(eso, "async_add_external_statistics", enqueue)

    await eso.async_insert_statistics(hass, OBJECT, original)
    await eso._async_sync_recorder(hass)
    await eso.async_insert_statistics(hass, OBJECT, original, repair_following=True)
    enqueue.assert_called_once()

    await eso.async_insert_statistics(
        hass, OBJECT, {"P+": {first: 1.0, second: 4.0}}, repair_following=True
    )
    await eso._async_sync_recorder(hass)
    assert enqueue.call_count == 2
    queued = enqueue.call_args.args[2]
    assert [(row["start"].timestamp(), row["state"], row["sum"]) for row in queued] == [
        (second, 4.0, 5.0), (third, 3.0, 8.0)
    ]
    stat_id = eso._statistic_id(OBJECT, "consumed")
    rows = await recorder_mock.async_add_executor_job(
        statistics_during_period, hass, eso.utc_hour(first), None,
        {stat_id}, "hour", None, {"state", "sum"},
    )
    assert [(r["state"], r["sum"]) for r in rows[stat_id]] == [
        (1.0, 1.0), (4.0, 5.0), (3.0, 8.0)
    ]


async def test_missing_price_count_is_separate_from_imported_energy(recorder_mock, hass, monkeypatch):
    first = day_start(datetime.now(METER_TIMEZONE).date() - timedelta(days=3)).timestamp()
    obj = {**OBJECT, "price_entity": "sensor.fixture_price"}
    dataset = {"P+": {first: 1.0, first + 3600: 4.0}}

    async def prices(*args):
        return {first: 0.20}

    monkeypatch.setattr(eso, "_async_generate_price_dict", prices)
    await eso.async_insert_statistics(hass, obj, dataset)
    assert await eso.async_insert_cost_statistics(hass, obj, dataset) == 1
    await eso._async_sync_recorder(hass)
    energy_id = eso._statistic_id(obj, "consumed")
    cost_id = eso._statistic_id(obj, "cost")
    rows = await recorder_mock.async_add_executor_job(
        statistics_during_period, hass, eso.utc_hour(first), None,
        {energy_id, cost_id}, "hour", None, {"state"},
    )
    assert [r["state"] for r in rows[energy_id]] == [1.0, 4.0]
    assert [r["state"] for r in rows[cost_id]] == [0.20]


def dataset_on(*days):
    return {"P+": {ts: 1.0 for day in days for ts in hourly_timestamps(day)}}


def mock_ignitis_entry(hass):
    entry = MockConfigEntry(
        domain="eso",
        unique_id="ignitis:fixture@example.invalid",
        data={"provider": "ignitis", "username": "fixture@example.invalid", "password": "fixture-password"},
        subentries_data=[{
            "subentry_type": "object",
            "unique_id": OBJECT["id"],
            "title": OBJECT["name"],
            "data": {key: value for key, value in OBJECT.items() if key != "statistic_object_id"},
        }],
    )
    entry.add_to_hass(hass)
    return entry


async def test_recovery_reads_pending_store_and_groups_uninterrupted_days(
    recorder_mock, hass, monkeypatch
):
    today = datetime.now(METER_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    oldest = today - timedelta(days=9)
    missing = oldest + timedelta(days=2)
    queued = [oldest + timedelta(days=i) for i in range(8)]
    entry = mock_ignitis_entry(hass)
    backing_store = eso._pending_days_store(hass, entry)
    await backing_store.async_save({
        "pending_days": [day.isoformat() for day in queued],
        "last_attempted_day": (yesterday - timedelta(days=1)).isoformat(),
    })

    calls = []

    def login(self):
        calls.append("login")

    def daily(self, obj, now):
        calls.append("daily")
        self.dataset[obj] = dataset_on(yesterday)

    def history(self, obj, start, end):
        calls.append((start.date(), end.date()))
        days = (
            start.date() + timedelta(days=i)
            for i in range((end.date() - start.date()).days + 1)
        )
        self.dataset[obj] = dataset_on(*(day for day in days if day != missing))

    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset_range", history)
    assert await hass.config_entries.async_setup(entry.entry_id)

    assert await entry.runtime_data.async_import(day_start(today), recover_pending=True)
    assert calls == ["login", "daily", (queued[0], queued[6]), (queued[7], queued[7])]
    assert (await backing_store.async_load())["pending_days"] == [missing.isoformat()]

    assert await hass.config_entries.async_reload(entry.entry_id)
    calls.clear()
    assert await entry.runtime_data.async_import(day_start(today), recover_pending=True)
    assert calls == ["login", "daily", (missing, missing)]
    assert (await backing_store.async_load())["pending_days"] == [missing.isoformat()]


async def test_reload_during_recovery_keeps_unfinished_day_pending(
    recorder_mock, hass, monkeypatch
):
    today = datetime.now(METER_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    pending = today - timedelta(days=4)
    entry = mock_ignitis_entry(hass)
    store = eso._pending_days_store(hass, entry)
    await store.async_save({
        "pending_days": [pending.isoformat()],
        "last_attempted_day": (yesterday - timedelta(days=1)).isoformat(),
    })
    started = asyncio.Event()
    release = Event()

    def daily(self, obj, now):
        self.dataset[obj] = dataset_on(yesterday)

    def paused_history(self, obj, start, end):
        hass.loop.call_soon_threadsafe(started.set)
        if not release.wait(10):
            raise TimeoutError("Fixture history request was not released")
        self.dataset[obj] = dataset_on(pending)

    monkeypatch.setattr(eso.IgnitisClient, "login", Mock())
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset_range", paused_history)
    assert await hass.config_entries.async_setup(entry.entry_id)
    task = asyncio.create_task(entry.runtime_data.async_import(day_start(today), recover_pending=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await hass.config_entries.async_reload(entry.entry_id)
    finally:
        release.set()
        await task
    assert (await store.async_load())["pending_days"] == [pending.isoformat()]

    def history(self, obj, start, end):
        self.dataset[obj] = dataset_on(pending)

    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset_range", history)
    assert await entry.runtime_data.async_import(day_start(today), recover_pending=True)
    assert (await store.async_load())["pending_days"] == []


@pytest.mark.parametrize("error", [ESOAuthError, ESORateLimitError])
async def test_auth_failure_or_throttle_stops_remaining_recovery_windows(
    recorder_mock, hass, monkeypatch, error
):
    today = datetime.now(METER_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    pending = [today - timedelta(days=6), today - timedelta(days=3)]
    entry = mock_ignitis_entry(hass)
    backing_store = eso._pending_days_store(hass, entry)
    await backing_store.async_save({
        "pending_days": [day.isoformat() for day in pending],
        "last_attempted_day": (yesterday - timedelta(days=1)).isoformat(),
    })
    login = Mock()
    history = Mock(side_effect=error("Fixture recovery failure"))
    reauth = Mock()

    def daily(self, obj, now):
        self.dataset[obj] = dataset_on(yesterday)

    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset_range", history)
    monkeypatch.setattr(type(entry), "async_start_reauth", reauth)
    assert await hass.config_entries.async_setup(entry.entry_id)

    assert await entry.runtime_data.async_import(day_start(today), recover_pending=True)
    login.assert_called_once()
    history.assert_called_once()
    assert reauth.call_count == (1 if error is ESOAuthError else 0)
    assert (await backing_store.async_load())["pending_days"] == [day.isoformat() for day in pending]


@pytest.mark.parametrize("scenario", ["early", "complete", "missing"])
async def test_startup_checks_import_window_and_recorder(
    recorder_mock, hass, monkeypatch, scenario
):
    today = datetime.now(METER_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    entry = mock_ignitis_entry(hass)
    login = Mock()

    def daily(self, obj, now):
        self.dataset[obj] = dataset_on(yesterday)

    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    assert await hass.config_entries.async_setup(entry.entry_id)

    if scenario == "complete":
        obj, = eso._entry_objects(entry)
        await eso.async_insert_statistics(hass, obj, dataset_on(yesterday))
    await hass.async_block_till_done()
    now = day_start(today).replace(hour=8 if scenario == "early" else 15)
    assert await entry.runtime_data.async_import(now, recover_pending=True, startup=True)
    await hass.async_block_till_done()

    assert login.call_count == (1 if scenario == "missing" else 0)
    if scenario == "missing":
        assert entry.runtime_data.import_status["outcome"] == "success"
        assert entry.runtime_data.import_status["pending_dates"] == []
        assert entry.runtime_data.import_status["last_successful_import"]
        assert any(
            state.state == "success" and state.attributes.get("last_successful_import")
            for state in hass.states.async_all("sensor")
        )


async def test_cost_backfill_uses_recorder_without_provider_login(recorder_mock, hass, monkeypatch):
    entry = mock_ignitis_entry(hass)
    subentry = next(iter(entry.subentries.values()))
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, "price_entity": "sensor.fixture_price"}
    )
    login = Mock(side_effect=AssertionError("Cost backfill must not contact the provider"))
    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    assert await hass.config_entries.async_setup(entry.entry_id)
    obj, = eso._entry_objects(entry)
    day = datetime.now(METER_TIMEZONE).date() - timedelta(days=3)
    first = day_start(day).timestamp()
    second = first + 3600
    await eso.async_insert_statistics(hass, obj, {"P+": {first: 1.0, second: 2.0}})

    async def prices(*args):
        return {first: 0.25, second: 0.50}

    monkeypatch.setattr(eso, "_async_generate_price_dict", prices)
    for _ in range(2):
        await hass.services.async_call(
            "eso", "backfill_cost", {"date_from": day.isoformat(), "date_to": day.isoformat()},
            blocking=True,
        )
    stat = eso._statistic_id(obj, "cost")
    rows = await recorder_mock.async_add_executor_job(
        statistics_during_period, hass, eso.utc_hour(first), None, {stat}, "hour", None, {"sum"},
    )
    assert [row["sum"] for row in rows[stat]] == [0.25, 1.25]
    login.assert_not_called()


async def test_recovery_skips_days_that_recorder_already_has(recorder_mock, hass, monkeypatch):
    today = datetime.now(METER_TIMEZONE).date()
    yesterday = today - timedelta(days=1)
    first = today - timedelta(days=4)
    second = first + timedelta(days=1)
    entry = mock_ignitis_entry(hass)
    login = Mock()
    calls = []

    def daily(self, obj, now):
        self.dataset[obj] = dataset_on(yesterday)

    def history(self, obj, start, end):
        calls.append((start.date(), end.date()))
        self.dataset[obj] = dataset_on(second)

    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset_range", history)
    assert await hass.config_entries.async_setup(entry.entry_id)
    obj, = eso._entry_objects(entry)
    await eso.async_insert_statistics(hass, obj, dataset_on(first))
    store = eso._pending_days_store(hass, entry)
    await store.async_save({
        "pending_days": [first.isoformat(), second.isoformat()],
        "last_attempted_day": (yesterday - timedelta(days=1)).isoformat(),
    })
    assert await entry.runtime_data.async_import(day_start(today), recover_pending=True)
    assert calls == [(second, second)]
    assert (await store.async_load())["pending_days"] == []


async def test_retry_after_defers_import_and_controls_retry_timer(
    recorder_mock, hass, monkeypatch
):
    entry = mock_ignitis_entry(hass)
    login = Mock(side_effect=ESORateLimitError("Fixture throttle", "1800"))
    timer = Mock(return_value=Mock())
    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso, "async_call_later", timer)
    assert await hass.config_entries.async_setup(entry.entry_id)
    now = datetime.now(METER_TIMEZONE)
    assert not await entry.runtime_data.async_import(now)
    assert timer.call_args.args[1] == 1800
    assert entry.runtime_data.import_status["retry_not_before"]
    assert not await entry.runtime_data.async_import(now)
    login.assert_called_once()


async def test_new_account_imports_once(recorder_mock, hass, monkeypatch):
    entry = mock_ignitis_entry(hass)
    login = Mock()
    yesterday = datetime.now(METER_TIMEZONE).date() - timedelta(days=1)

    def daily(self, obj, now):
        self.dataset[obj] = dataset_on(yesterday)

    monkeypatch.setattr(eso.IgnitisClient, "login", login)
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", daily)
    hass.data[eso.INITIAL_IMPORTS_KEY] = {entry.unique_id}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    login.assert_called_once()
    assert entry.runtime_data.import_status["outcome"] == "success"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    login.assert_called_once()


async def test_manual_ignitis_import_keeps_pending_retry(recorder_mock, hass, monkeypatch):
    entry = mock_ignitis_entry(hass)
    cancel = Mock()
    timer = Mock(return_value=cancel)
    monkeypatch.setattr(eso.IgnitisClient, "login", Mock())
    monkeypatch.setattr(eso.IgnitisClient, "fetch_dataset", Mock())
    monkeypatch.setattr(eso, "async_call_later", timer)
    assert await hass.config_entries.async_setup(entry.entry_id)

    now = datetime.now(METER_TIMEZONE)
    assert not await entry.runtime_data.async_import(now)
    assert not await entry.runtime_data.async_import(now + timedelta(seconds=30))
    assert entry.runtime_data.import_status["last_failure"] == "awaiting_provider_data"
    timer.assert_called_once()
    cancel.assert_not_called()
