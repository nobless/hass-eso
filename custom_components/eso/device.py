"""Device registry information for an energy account."""

from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONF_PROVIDER, DEFAULT_PROVIDER, DOMAIN, PROVIDER_IGNITIS


def account_device_info(entry) -> DeviceInfo:
    """Group account controls and meter readings without using login identifiers."""
    provider = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
    name = "Ignitis" if provider == PROVIDER_IGNITIS else "ESO"
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"{name} Energy Account",
        manufacturer=name,
    )
