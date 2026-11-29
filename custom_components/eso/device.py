"""Device registry information for an energy account."""

from homeassistant.const import CONF_ID, CONF_NAME
from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONF_PROVIDER, DEFAULT_PROVIDER, DOMAIN, PROVIDER_IGNITIS


def account_device_info(entry) -> DeviceInfo:
    """Group account controls without using login identifiers."""
    provider = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
    name = "Ignitis" if provider == PROVIDER_IGNITIS else "ESO"
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"{name} Energy Account",
        manufacturer=name,
    )


def meter_device_info(entry, subentry) -> DeviceInfo:
    """Keep each meter device owned by its own config subentry."""
    account = account_device_info(entry)
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_meter_{subentry.subentry_id}")},
        name=subentry.data.get(CONF_NAME) or str(subentry.data[CONF_ID]),
        manufacturer=account["manufacturer"],
        model="Electricity meter",
        configuration_url=(
            f"https://mano.eso.lt/objects/{subentry.data[CONF_ID]}"
            if account["manufacturer"] == "ESO"
            else None
        ),
    )
