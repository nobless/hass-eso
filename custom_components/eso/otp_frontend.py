"""Load the ESO code-entry enhancement when the HA frontend is available."""

from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

_MODULE_URL = "/eso-otp-dialog.js"


async def async_register_otp_frontend(hass: HomeAssistant) -> None:
    """Register once, leaving the native flow usable in headless installations."""
    if "frontend" not in hass.config.components or _MODULE_URL in hass.data:
        return
    hass.data[_MODULE_URL] = True
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(_MODULE_URL, str(Path(__file__).with_name("otp-dialog.js")), False)]
        )
    except Exception:
        hass.data.pop(_MODULE_URL, None)
        raise
    frontend.add_extra_js_url(hass, _MODULE_URL)
