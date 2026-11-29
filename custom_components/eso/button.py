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
        self._attr_name = f"{entry.title} Import now"
        self._attr_unique_id = f"{entry.entry_id}_import_now"

    async def async_press(self):
        if not await self._entry.runtime_data.async_import(dt_util.now()):
            raise HomeAssistantError("Import incomplete. Check the account's Import status and logs.")
