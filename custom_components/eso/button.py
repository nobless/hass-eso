"""Manual import button for each energy account."""

import asyncio

from homeassistant.components.button import ButtonEntity
from homeassistant.const import CONF_ID
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import SUBENTRY_TYPE_OBJECT
from .device import account_device_info, meter_device_info


async def async_setup_entry(hass, entry, async_add_entities):
    """Expose an account-scoped manual import."""
    meters = [sub for sub in entry.subentries.values() if sub.subentry_type == SUBENTRY_TYPE_OBJECT]
    if not meters:
        async_add_entities([ImportNowButton(entry)])
    for index, meter in enumerate(meters):
        entities = [ImportNowButton(entry, meter, primary=index == 0)]
        if entry.runtime_data.async_refresh_eso_details is not None:
            entities.append(RefreshESOReportButton(entry, meter))
        async_add_entities(
            entities,
            config_subentry_id=meter.subentry_id,
        )


class ImportNowButton(ButtonEntity):
    """Run the same import as the account's scheduled job."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:sync"

    def __init__(self, entry, meter=None, *, primary=True):
        self._entry = entry
        self._attr_device_info = meter_device_info(entry, meter) if meter else account_device_info(entry)
        self._attr_translation_key = "import_now"
        self._attr_unique_id = f"{entry.entry_id}_import_now"
        if not primary:
            self._attr_unique_id += f"_{meter.subentry_id}"

    async def async_press(self):
        if not await self._entry.runtime_data.async_import(dt_util.now()):
            status = self._entry.runtime_data.import_status
            if status.get("last_failure") == "awaiting_provider_data":
                return
            reason = {
                "reauthentication_required": "Reauthenticate ESO with a fresh email code, then retry.",
                "recorder_timeout": "Recorder did not respond. Try again once the database is available.",
                "authentication": "Check the account credentials and reauthenticate.",
                "rate_limited": "The provider is rate limiting requests. Try again after the cooldown.",
                "incomplete_data": "Some meter data or balance readings could not be imported. Check the integration logs.",
            }.get(status.get("last_failure"), "Check Import status and the integration logs.")
            raise HomeAssistantError(f"Import incomplete. {reason}")



class RefreshESOReportButton(ButtonEntity):
    """Refresh ESO portal meter details and the annual report."""

    _attr_has_entity_name = True
    _attr_translation_key = "refresh_eso_report"
    _attr_icon = "mdi:refresh"

    def __init__(self, entry, meter):
        self._entry = entry
        self._object_id = meter.data[CONF_ID]
        self._attr_device_info = meter_device_info(entry, meter)
        self._attr_unique_id = f"{entry.entry_id}_{meter.subentry_id}_refresh_eso_report"

    async def async_press(self):
        # Keep the lock held until the shared HTTP session finishes its requests,
        # even if the frontend stops waiting for the button action.
        task = self.hass.async_create_task(
            self._entry.runtime_data.async_refresh_eso_details(self._object_id),
            "Refresh ESO report",
        )
        if not await asyncio.shield(task):
            raise HomeAssistantError(
                "ESO report could not be refreshed. Check sign-in and the portal's selected meter."
            )
