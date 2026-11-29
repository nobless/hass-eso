"""Manual import button for each energy account."""

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .device import account_device_info


async def async_setup_entry(hass, entry, async_add_entities):
    """Expose an account-scoped manual import."""
    async_add_entities([ImportNowButton(entry)])


class ImportNowButton(ButtonEntity):
    """Run the same import as the account's scheduled job."""

    _attr_icon = "mdi:sync"

    def __init__(self, entry):
        self._entry = entry
        self._attr_device_info = account_device_info(entry)
        self._attr_name = "Import now"
        self._attr_unique_id = f"{entry.entry_id}_import_now"

    async def async_press(self):
        if not await self._entry.runtime_data.async_import(dt_util.now()):
            status = self._entry.runtime_data.import_status
            reason = {
                "reauthentication_required": "Reauthenticate ESO with a fresh email code, then retry.",
                "authentication": "Check the account credentials and reauthenticate.",
                "rate_limited": "The provider is rate limiting requests. Try again after the cooldown.",
                "incomplete_data": "Some meter data or balance readings could not be imported. Check the integration logs.",
            }.get(status.get("last_failure"), "Check Import status and the integration logs.")
            raise HomeAssistantError(f"Import incomplete. {reason}")
