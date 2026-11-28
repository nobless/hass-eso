"""Reserve stable Recorder and sensor IDs for objects across config entries."""

import asyncio
from hashlib import sha256
import json
import logging
import re

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ID, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import CONF_PROVIDER, DEFAULT_PROVIDER, DOMAIN, SUBENTRY_TYPE_OBJECT

_LOGGER = logging.getLogger(__name__)
_STORAGE_KEY = f"{DOMAIN}.object_ids"
_STORAGE_LOCK = f"{_STORAGE_KEY}.lock"
_LEGACY_ID = re.compile(r"[a-z0-9_]{1,180}")


def _identity(entry: ConfigEntry, object_id: str) -> str:
    return sha256(json.dumps([
        entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER),
        entry.data[CONF_USERNAME].lower(),
        object_id,
    ]).encode()).hexdigest()


async def async_reserve_object_ids(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Keep the original key for its first owner and persist any new assignment."""
    async with hass.data.setdefault(_STORAGE_LOCK, asyncio.Lock()):
        store = Store[dict[str, str]](hass, 1, _STORAGE_KEY)
        reserved = await store.async_load() or {}
        used = set(reserved.values())
        changed = False
        # Load order can vary after a restart. Reserve IDs across all configured
        # accounts in creation order so an existing owner keeps its legacy ID.
        entries = sorted(
            hass.config_entries.async_entries(DOMAIN),
            key=lambda item: (item.created_at, item.entry_id),
        )
        for account in entries:
            for item in account.subentries.values():
                if item.subentry_type != SUBENTRY_TYPE_OBJECT:
                    continue
                object_id = str(item.data[CONF_ID])
                identity = _identity(account, object_id)
                if identity in reserved:
                    continue
                storage_id = object_id
                if not _LEGACY_ID.fullmatch(object_id) or object_id in used:
                    storage_id = f"object_{identity}"
                    # A raw provider ID can itself look like a reserved ID.
                    while storage_id in used:
                        storage_id = f"object_{sha256(storage_id.encode()).hexdigest()}"
                    _LOGGER.warning(
                        "Account %s: allocated a separate statistics and sensor ID for object %s (%s)",
                        account.entry_id, object_id, storage_id,
                    )
                reserved[identity] = storage_id
                used.add(storage_id)
                changed = True
        if changed:
            # Keep reservations after removing an entry: old statistics and
            # dashboards still refer to these IDs, and re-adding can reuse them.
            await store.async_save(reserved)
        return {
            str(item.data[CONF_ID]): reserved[_identity(entry, str(item.data[CONF_ID]))]
            for item in entry.subentries.values()
            if item.subentry_type == SUBENTRY_TYPE_OBJECT
        }
