"""Config flow for the ESO Energy Consumption integration."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryData,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

from .const import (
    DAILY_IMPORT_WINDOW_SECONDS,
    DAILY_IMPORT_WINDOW_START_HOUR,
    DAILY_IMPORT_WINDOW_START_MINUTE,
    IGNITIS_IMPORT_HOUR,
    IGNITIS_IMPORT_MINUTE,
    account_title,
    AUTH_TYPES,
    CONF_AUTH_TYPE,
    CONF_CONSUMED,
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
    DEFAULT_AUTH_TYPE,
    DEFAULT_IMAP_FOLDER,
    DEFAULT_IMAP_HOST,
    DEFAULT_IMAP_PORT,
    DEFAULT_IMAP_SENDER,
    DEFAULT_PRICE_CURRENCY,
    DEFAULT_PROVIDER,
    DOMAIN,
    INITIAL_IMPORTS_KEY,
    PROVIDER_ESO,
    PROVIDER_IGNITIS,
    PROVIDERS,
    SUBENTRY_TYPE_OBJECT,
)
from .eso_client import (
    ESOAuthError,
    ESOChallengeExpired,
    ESOClient,
    ESOCodeFormError,
    ESOConnectionError,
    ESOError,
    ESOIMAPError,
    ESOInvalidCode,
    ESOLoginPageError,
    ESOManualCodeRequired,
    ESORateLimitError,
    ESOTwoFactorError,
    session_filename,
)
from .ignitis_client import IgnitisClient

_LOGGER = logging.getLogger(__name__)

CONF_ID = "id"
CONF_NAME = "name"
CONF_SELECTED = "selected"
CONF_OBJECT = "object"
CONF_OTP_CODE = "code"
_OTP_RESEND_ACTION = "eso-resend-code"
# Distinct form-field keys for the mailbox so they never collide with the ESO
# account username/password when shown on the same form.
CONF_IMAP_USERNAME = "imap_username"
CONF_IMAP_PASSWORD = "imap_password"

# The frontend leaves translation-only menu rows blank when its strings are
# missing or stale. Send labels with the step IDs so the choices stay visible.
IMAP_CODE_LABEL = "Read codes automatically via IMAP"
MANUAL_CODE_LABEL = "Enter the email code manually"


def _imap_schema(stored: dict | None = None) -> vol.Schema:
    stored = stored or {}
    password_field = vol.Optional if stored.get(CONF_PASSWORD) else vol.Required
    return vol.Schema(
        {
            vol.Required(
                CONF_IMAP_USERNAME, default=stored.get(CONF_USERNAME, "")
            ): str,
            password_field(CONF_IMAP_PASSWORD): str,
            vol.Required(
                CONF_IMAP_HOST, default=stored.get(CONF_IMAP_HOST, DEFAULT_IMAP_HOST)
            ): str,
            vol.Required(
                CONF_IMAP_PORT, default=stored.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT)
            ): cv.port,
            vol.Required(
                CONF_IMAP_SENDER,
                default=stored.get(CONF_IMAP_SENDER, DEFAULT_IMAP_SENDER),
            ): str,
            vol.Required(
                CONF_IMAP_FOLDER,
                default=stored.get(CONF_IMAP_FOLDER, DEFAULT_IMAP_FOLDER),
            ): str,
        }
    )


def _build_imap_config(user_input: dict, stored: dict | None = None) -> dict:
    """Keep a blank mailbox password only for the same server and username."""
    imap = {
        CONF_USERNAME: user_input.get(CONF_IMAP_USERNAME, ""),
        CONF_PASSWORD: user_input.get(CONF_IMAP_PASSWORD) or "",
        CONF_IMAP_HOST: user_input.get(CONF_IMAP_HOST, DEFAULT_IMAP_HOST),
        CONF_IMAP_PORT: user_input.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT),
        CONF_IMAP_SENDER: user_input.get(CONF_IMAP_SENDER, DEFAULT_IMAP_SENDER),
        CONF_IMAP_FOLDER: user_input.get(CONF_IMAP_FOLDER, DEFAULT_IMAP_FOLDER),
    }

    if (
        not imap[CONF_PASSWORD]
        and stored
        and imap[CONF_USERNAME] == stored.get(CONF_USERNAME)
        and imap[CONF_IMAP_HOST].casefold() == stored.get(CONF_IMAP_HOST, DEFAULT_IMAP_HOST).casefold()
        and imap[CONF_IMAP_PORT] == stored.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT)
    ):
        imap[CONF_PASSWORD] = stored.get(CONF_PASSWORD, "")
    return imap


def _runtime_imap(imap: dict | None) -> dict | None:
    """Map a stored IMAP block to the keyword shape ESOClient expects."""
    if not imap:
        return None
    return {
        "host": imap[CONF_IMAP_HOST],
        "port": imap[CONF_IMAP_PORT],
        "username": imap[CONF_USERNAME],
        "password": imap[CONF_PASSWORD],
        "sender": imap[CONF_IMAP_SENDER],
        "folder": imap[CONF_IMAP_FOLDER],
    }


async def _validate_credentials(hass, client: ESOClient | IgnitisClient) -> str | None:
    try:
        if isinstance(client, ESOClient):
            await hass.async_add_executor_job(client.check_mailbox)
        if not await hass.async_add_executor_job(client.check_password):
            return "invalid_auth"
    except ESOError as error:
        return _login_error(error)
    return None


def _provider_selector() -> selector.SelectSelector:
    """A translatable dropdown of the available data providers."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=PROVIDERS,
            translation_key=CONF_PROVIDER,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _auth_type_selector() -> selector.SelectSelector:
    """A translatable dropdown of the Ignitis login methods."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=AUTH_TYPES,
            translation_key=CONF_AUTH_TYPE,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _make_client(
    hass,
    provider: str,
    username: str,
    password: str,
    imap: dict | None = None,
    auth_type: str = DEFAULT_AUTH_TYPE,
    *,
    manual_2fa: bool = False,
) -> ESOClient | IgnitisClient:
    """Build the data-provider client for validation and object discovery."""
    if provider == PROVIDER_IGNITIS:
        return IgnitisClient(
            username=username, password=password, auth_type=auth_type
        )
    return ESOClient(
        username=username,
        password=password,
        imap_config=_runtime_imap(imap),
        session_file=hass.config.path(
            session_filename(username, manual_2fa=manual_2fa)
        ),
        manual_2fa=manual_2fa,
    )


def _unique_id(provider: str, username: str) -> str:
    """Namespace the unique id per provider so the same email can be used on
    both providers. ESO keeps the bare username for backward compatibility."""
    if provider == PROVIDER_ESO:
        return username.lower()
    return f"{provider}:{username.lower()}"


def _settings_schema(defaults: dict, provider: str) -> vol.Schema:
    """Schema for a single object's settings (used for add & reconfigure)."""
    schema = vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
            vol.Required(
                CONF_CONSUMED, default=defaults.get(CONF_CONSUMED, True)
            ): bool,
            vol.Required(
                CONF_RETURNED, default=defaults.get(CONF_RETURNED, False)
            ): bool,
            vol.Optional(
                CONF_PRICE_ENTITY,
                description={"suggested_value": defaults.get(CONF_PRICE_ENTITY)},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(filter={"domain": "sensor"})
            ),
            vol.Required(
                CONF_PRICE_CURRENCY,
                default=defaults.get(CONF_PRICE_CURRENCY, DEFAULT_PRICE_CURRENCY),
            ): str,
            vol.Optional(
                CONF_FIXED_PRICE,
                description={"suggested_value": defaults.get(CONF_FIXED_PRICE)},
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(mode="box", step="any")
            ),
        }
    )
    if provider == PROVIDER_IGNITIS:
        return schema.extend({
            vol.Required(
                CONF_EXPORT_BALANCE, default=defaults.get(CONF_EXPORT_BALANCE, False)
            ): bool,
        })
    return schema


def _object_from_settings(obj_id: str, name: str, user_input: dict) -> dict:
    """Build a stored object dict from a settings form submission."""
    obj = {
        CONF_ID: str(obj_id),
        CONF_NAME: name,
        CONF_CONSUMED: user_input[CONF_CONSUMED],
        CONF_RETURNED: user_input[CONF_RETURNED],
        CONF_PRICE_CURRENCY: user_input[CONF_PRICE_CURRENCY],
        CONF_EXPORT_BALANCE: user_input.get(CONF_EXPORT_BALANCE, False),
    }
    price_entity = user_input.get(CONF_PRICE_ENTITY)
    if price_entity:
        obj[CONF_PRICE_ENTITY] = price_entity
    fixed_price = user_input.get(CONF_FIXED_PRICE)
    if fixed_price is not None:
        obj[CONF_FIXED_PRICE] = fixed_price
    return obj


def _object_subentry(obj: dict) -> ConfigSubentryData:
    """Wrap an object dict as an object subentry."""
    return ConfigSubentryData(
        data=obj,
        subentry_type=SUBENTRY_TYPE_OBJECT,
        title=obj[CONF_NAME],
        unique_id=str(obj[CONF_ID]),
    )


def _login_error(error: ESOError) -> str:
    if isinstance(error, ESORateLimitError):
        return "provider_rate_limited"
    if isinstance(error, ESOLoginPageError):
        return "eso_unexpected_page"
    if isinstance(error, ESOCodeFormError):
        return "eso_code_unavailable"
    if isinstance(error, ESOChallengeExpired):
        return "eso_code_expired"
    if isinstance(error, ESOIMAPError):
        return "imap_failed"
    if isinstance(error, ESOTwoFactorError):
        return "twofa_failed"
    if isinstance(error, ESOConnectionError):
        return "cannot_connect"
    if isinstance(error, ESOAuthError):
        return "invalid_auth"
    return "unknown"


class _ManualTwoFactorFlow:
    """Share the two-step ESO challenge between setup, options, and reauth."""

    _manual_client: ESOClient | None = None

    async def async_step_manual_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .otp_frontend import async_register_otp_frontend

        await async_register_otp_frontend(self.hass)
        username, password = self._manual_credentials()
        if self._manual_client is not None and self._manual_client.username == username:
            password = self._manual_client.password
        client = ESOClient(
            username,
            (user_input or {}).get(CONF_PASSWORD) or password,
            session_file=self.hass.config.path(session_filename(username, manual_2fa=True)),
            manual_2fa=True,
        )
        try:
            authenticated = await self.hass.async_add_executor_job(client.begin_manual_login)
        except ESOError as error:
            return self._show_manual_login({"base": _login_error(error)})
        if authenticated:
            self._manual_client = None
            return await self._async_manual_login_complete(client)
        # Keep the accepted password with the pending challenge, in flow memory.
        self._manual_client = client
        return self._show_manual_otp({})

    def _show_manual_login(self, errors: dict[str, str]) -> ConfigFlowResult:
        username, _ = self._manual_credentials()
        return self.async_show_form(
            step_id="manual_login",
            data_schema=vol.Schema(
                {vol.Required(CONF_PASSWORD): str} if errors.get("base") == "invalid_auth" else {}
            ),
            errors=errors,
            description_placeholders={"username": username},
        )

    async def async_step_manual_resend(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_manual_login()

    async def async_step_manual_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input.get(CONF_OTP_CODE, "").strip()
            if code == _OTP_RESEND_ACTION:
                return await self.async_step_manual_resend()
            if not code:
                return self._show_manual_otp({CONF_OTP_CODE: "invalid_otp"})
            if self._manual_client is None:
                return self._show_manual_login({"base": "eso_code_expired"})
            if not re.fullmatch(r"[0-9]{6}", code):
                errors[CONF_OTP_CODE] = "invalid_otp"
            else:
                # Keep Drupal's challenge and cookies in memory on this flow.
                # Only an authenticated session is saved, never the code.
                try:
                    await self.hass.async_add_executor_job(
                        self._manual_client.submit_manual_code, code
                    )
                except (ESOChallengeExpired, ESOCodeFormError, ESOLoginPageError) as error:
                    return self._show_manual_login({"base": _login_error(error)})
                except ESOInvalidCode:
                    errors[CONF_OTP_CODE] = "invalid_otp"
                except ESOError as error:
                    errors["base"] = _login_error(error)
                else:
                    client = self._manual_client
                    self._manual_client = None
                    return await self._async_manual_login_complete(client)
        return self._show_manual_otp(errors)

    def _show_manual_otp(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="manual_otp",
            data_schema=vol.Schema({vol.Optional(CONF_OTP_CODE): str}),
            errors=errors,
        )


class ESOConfigFlow(_ManualTwoFactorFlow, ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ESO Energy Consumption."""

    VERSION = 1

    def __init__(self) -> None:
        self._provider: str = DEFAULT_PROVIDER
        self._username: str | None = None
        self._password: str | None = None
        self._auth_type: str = DEFAULT_AUTH_TYPE
        self._imap: dict | None = None
        self._discovered: list[dict] = []
        self._reauth_entry: ConfigEntry | None = None

    # ---- step 1: provider + credentials -----------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._provider = user_input[CONF_PROVIDER]
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            await self.async_set_unique_id(
                _unique_id(self._provider, self._username)
            )
            self._abort_if_unique_id_configured()
            if self._provider == PROVIDER_IGNITIS:
                return await self.async_step_ignitis_auth()
            # An ESO password check sends an email code on its own. Start
            # authentication only after the user has picked a delivery mode.
            return await self.async_step_eso_2fa()

        schema = vol.Schema(
            {
                vol.Required(CONF_PROVIDER, default=DEFAULT_PROVIDER): _provider_selector(),
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    # ---- step 1b: Ignitis login method -------------------------------------

    async def async_step_ignitis_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in once and use that response to discover the account's meters."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._auth_type = user_input[CONF_AUTH_TYPE]
            self._password = user_input.get(CONF_PASSWORD) or self._password
            client = _make_client(
                self.hass,
                self._provider,
                self._username,
                self._password,
                auth_type=self._auth_type,
            )
            try:
                self._discovered = await self.hass.async_add_executor_job(
                    client.discover_objects
                )
            except ESOError as error:
                errors["base"] = _login_error(error)
            else:
                if not self._discovered:
                    return self.async_abort(reason="no_objects")
                return await self.async_step_objects()

        return self._show_ignitis_auth_form(errors)

    def _show_ignitis_auth_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        schema = vol.Schema(
            {vol.Required(CONF_AUTH_TYPE, default=self._auth_type): _auth_type_selector()}
        )
        if errors.get("base") == "invalid_auth":
            # A retry can use another login method with the same password.
            # Provide a blank field only when the credentials might need correcting.
            schema = schema.extend({vol.Optional(CONF_PASSWORD): str})
        return self.async_show_form(
            step_id="ignitis_auth",
            data_schema=schema,
            errors=errors,
            description_placeholders={"username": self._username},
        )

    # ---- step 2: ESO two-factor -------------------------------------------

    async def async_step_eso_2fa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="eso_2fa",
            menu_options={"imap": IMAP_CODE_LABEL, "manual_login": MANUAL_CODE_LABEL},
        )

    def _manual_credentials(self) -> tuple[str, str]:
        if self._reauth_entry is not None:
            data = self._reauth_entry.data
            return data[CONF_USERNAME], data[CONF_PASSWORD]
        assert self._username is not None and self._password is not None
        return self._username, self._password

    async def _async_manual_login_complete(self, client: ESOClient) -> ConfigFlowResult:
        if self._reauth_entry is not None:
            data = dict(self._reauth_entry.data)
            data.pop(CONF_IMAP, None)
            data.update({CONF_PASSWORD: client.password, CONF_MANUAL_2FA: True})
            return self._finish_reauth(self._reauth_entry, data)

        try:
            self._discovered = await self.hass.async_add_executor_job(
                client.discover_authenticated_objects
            )
        except ESOManualCodeRequired:
            return self._show_manual_login({"base": "eso_code_expired"})
        except ESOError:
            return self.async_abort(reason="manual_discovery_failed")
        if not self._discovered:
            return self.async_abort(reason="no_objects")
        self._password = client.password
        return await self.async_step_objects()

    async def async_step_imap(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_IMAP_USERNAME) or not user_input.get(
                CONF_IMAP_PASSWORD
            ):
                errors["base"] = "imap_required"
            else:
                self._imap = _build_imap_config(user_input)
                self._password = user_input.get(CONF_PASSWORD) or self._password
                return await self.async_step_objects()
        return self._show_imap_form(errors)

    def _show_imap_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        schema = _imap_schema()
        if errors.get("base") == "invalid_auth":
            schema = schema.extend({vol.Optional(CONF_PASSWORD): str})
        return self.async_show_form(step_id="imap", data_schema=schema, errors=errors)

    # ---- step 3: discovered objects ---------------------------------------

    async def async_step_objects(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if not self._discovered:
            client = _make_client(
                self.hass,
                self._provider,
                self._username,
                self._password,
                self._imap,
                auth_type=self._auth_type,
            )
            try:
                self._discovered = await self.hass.async_add_executor_job(
                    client.discover_objects
                )
            except ESOError as error:
                errors["base"] = _login_error(error)
            if errors:
                # Back to the step that owns the failing setting.
                if self._provider == PROVIDER_IGNITIS:
                    return self._show_ignitis_auth_form(errors)
                return self._show_imap_form(errors)
            if not self._discovered:
                return self.async_abort(reason="no_objects")

        choices = {obj[CONF_ID]: obj[CONF_NAME] for obj in self._discovered}

        if user_input is not None:
            selected = user_input[CONF_SELECTED]
            if not selected:
                errors["base"] = "no_objects_selected"
            else:
                subentries = [
                    _object_subentry(
                        {
                            CONF_ID: obj[CONF_ID],
                            CONF_NAME: obj[CONF_NAME],
                            CONF_CONSUMED: True,
                            CONF_RETURNED: False,
                            CONF_PRICE_CURRENCY: DEFAULT_PRICE_CURRENCY,
                        }
                    )
                    for obj in self._discovered
                    if obj[CONF_ID] in selected
                ]
                data: dict[str, Any] = {
                    CONF_PROVIDER: self._provider,
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                }
                if self._provider == PROVIDER_ESO:
                    if self._imap is None:
                        data[CONF_MANUAL_2FA] = True
                    else:
                        data[CONF_IMAP] = self._imap
                else:
                    data[CONF_AUTH_TYPE] = self._auth_type
                self.hass.data.setdefault(INITIAL_IMPORTS_KEY, set()).add(
                    _unique_id(self._provider, self._username)
                )
                return self.async_create_entry(
                    title=account_title(self._provider, self._username), data=data, subentries=subentries
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_SELECTED, default=list(choices)): cv.multi_select(
                    choices
                )
            }
        )
        return self.async_show_form(
            step_id="objects", data_schema=schema, errors=errors
        )

    # ---- YAML import ------------------------------------------------------

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        username = import_data[CONF_USERNAME]
        provider = import_data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
        await self.async_set_unique_id(_unique_id(provider, username))
        self._abort_if_unique_id_configured()

        data: dict[str, Any] = {
            CONF_PROVIDER: provider,
            CONF_USERNAME: username,
            CONF_PASSWORD: import_data[CONF_PASSWORD],
        }
        if provider == PROVIDER_IGNITIS:
            data[CONF_AUTH_TYPE] = import_data.get(CONF_AUTH_TYPE, DEFAULT_AUTH_TYPE)

        imap = import_data.get(CONF_IMAP)
        if imap and provider == PROVIDER_ESO:
            data[CONF_IMAP] = {
                CONF_USERNAME: imap[CONF_USERNAME],
                CONF_PASSWORD: imap[CONF_PASSWORD],
                CONF_IMAP_HOST: imap.get(CONF_IMAP_HOST, DEFAULT_IMAP_HOST),
                CONF_IMAP_PORT: imap.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT),
                CONF_IMAP_SENDER: imap.get(CONF_IMAP_SENDER, DEFAULT_IMAP_SENDER),
                CONF_IMAP_FOLDER: imap.get(CONF_IMAP_FOLDER, DEFAULT_IMAP_FOLDER),
            }

        subentries = []
        for obj in import_data.get(CONF_OBJECTS, []):
            entry = {
                CONF_ID: str(obj[CONF_ID]),
                CONF_NAME: obj[CONF_NAME],
                CONF_CONSUMED: obj.get(CONF_CONSUMED, True),
                CONF_RETURNED: obj.get(CONF_RETURNED, False),
                CONF_PRICE_CURRENCY: obj.get(
                    CONF_PRICE_CURRENCY, DEFAULT_PRICE_CURRENCY
                ),
                CONF_EXPORT_BALANCE: obj.get(CONF_EXPORT_BALANCE, False),
            }
            if obj.get(CONF_PRICE_ENTITY):
                entry[CONF_PRICE_ENTITY] = obj[CONF_PRICE_ENTITY]
            if obj.get(CONF_FIXED_PRICE) is not None:
                entry[CONF_FIXED_PRICE] = obj[CONF_FIXED_PRICE]
            subentries.append(_object_subentry(entry))

        return self.async_create_entry(
            title=account_title(data.get(CONF_PROVIDER, DEFAULT_PROVIDER), username),
            data=data, subentries=subentries
        )

    # ---- reauth (e.g. missing mailbox after a YAML import) -----------------

    @callback
    def _finish_reauth(self, entry: ConfigEntry, data: dict) -> ConfigFlowResult:
        updated = self.hass.config_entries.async_update_entry(entry, data=data)
        # A loaded entry already reloads through its update listener. An
        # unchanged entry still needs to resume after a renewed session.
        if not updated or not entry.update_listeners:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if self._reauth_entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_IGNITIS:
            return await self.async_step_ignitis_reauth()
        if self._reauth_entry.data.get(CONF_MANUAL_2FA):
            return await self.async_step_manual_login()
        return await self.async_step_reauth_2fa()

    async def async_step_reauth_2fa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        # Core dispatches to this step when a menu is resumed without a choice.
        return self.async_show_menu(
            step_id="reauth_2fa",
            menu_options={
                "reauth_confirm": "Update IMAP settings",
                "manual_login": MANUAL_CODE_LABEL,
            },
        )

    async def async_step_ignitis_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        data = entry.data
        auth_type = data.get(CONF_AUTH_TYPE, DEFAULT_AUTH_TYPE)
        errors: dict[str, str] = {}
        if user_input is not None:
            auth_type = user_input[CONF_AUTH_TYPE]
            password = user_input.get(CONF_PASSWORD) or data[CONF_PASSWORD]
            client = IgnitisClient(data[CONF_USERNAME], password, auth_type=auth_type)
            if error := await _validate_credentials(self.hass, client):
                errors["base"] = error
            else:
                return self._finish_reauth(
                    entry, {**data, CONF_PASSWORD: password, CONF_AUTH_TYPE: auth_type}
                )

        return self.async_show_form(
            step_id="ignitis_reauth",
            data_schema=vol.Schema({
                vol.Required(CONF_AUTH_TYPE, default=auth_type): _auth_type_selector(),
                vol.Optional(CONF_PASSWORD): str,
            }),
            errors=errors,
            description_placeholders={"username": data[CONF_USERNAME]},
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        username = entry.data[CONF_USERNAME]
        stored = entry.data.get(CONF_IMAP)

        if user_input is not None:
            password = user_input.get(CONF_PASSWORD) or entry.data[CONF_PASSWORD]
            imap = _build_imap_config(user_input, stored)
            if not imap[CONF_USERNAME] or not imap[CONF_PASSWORD]:
                errors["base"] = "imap_required"
            else:
                client = ESOClient(username, password, imap_config=_runtime_imap(imap))
                if error := await _validate_credentials(self.hass, client):
                    errors["base"] = error
                else:
                    data = {**entry.data, CONF_PASSWORD: password, CONF_IMAP: imap}
                    data.pop(CONF_MANUAL_2FA, None)
                    return self._finish_reauth(entry, data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_imap_schema(stored).extend({vol.Optional(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"username": username},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ESOOptionsFlow:
        return ESOOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_TYPE_OBJECT: ESOObjectSubentryFlow}


class ESOOptionsFlow(_ManualTwoFactorFlow, OptionsFlow):
    """Update the account login settings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        menu = {"schedule": "Import schedule", "account_login": "Account sign-in"}
        return self.async_show_menu(
            step_id="init",
            menu_options=menu,
            description_placeholders={"username": self.config_entry.data[CONF_USERNAME]},
        )

    async def async_step_account_login(self, user_input=None) -> ConfigFlowResult:
        if self.config_entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_ESO:
            return await self.async_step_eso_2fa()
        return await self._async_update_credentials("account_login", user_input)

    async def async_step_schedule(self, user_input=None) -> ConfigFlowResult:
        data = self.config_entry.data
        intervals = {"import_interval_days": (1, 7)}
        if data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_ESO:
            intervals["report_interval_days"] = (7, 30)

        errors = {}
        if user_input is not None:
            for key in intervals:
                if user_input[key] != int(user_input[key]):
                    errors[key] = "invalid_interval"
            if not errors:
                updated = {**data, **{key: int(user_input[key]) for key in intervals}}
                updated.pop("import_run_time", None)
                if not user_input.get("use_default_run_time") and (run_time := user_input.get("import_run_time")):
                    updated["import_run_time"] = run_time
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=updated
                )
                return self.async_create_entry(data=dict(self.config_entry.options))

        schema = {
            vol.Required(key, default=data.get(key, default)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=1, max=maximum, step=1, mode="box")
            )
            for key, (default, maximum) in intervals.items()
        }
        is_ignitis = data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_IGNITIS
        hour, minute = (
            (IGNITIS_IMPORT_HOUR, IGNITIS_IMPORT_MINUTE)
            if is_ignitis
            else (DAILY_IMPORT_WINDOW_START_HOUR, DAILY_IMPORT_WINDOW_START_MINUTE)
        )
        default_time = f"{hour:02d}:{minute:02d}:00"
        schema[vol.Optional("import_run_time", default=data.get("import_run_time") or default_time)] = (
            selector.TimeSelector()
        )
        schema[vol.Optional("use_default_run_time", default=not data.get("import_run_time"))] = bool
        if configured_time := data.get("import_run_time"):
            display_time = configured_time
        elif data.get(CONF_PROVIDER, DEFAULT_PROVIDER) == PROVIDER_IGNITIS:
            display_time = f"{IGNITIS_IMPORT_HOUR:02d}:{IGNITIS_IMPORT_MINUTE:02d}"
        else:
            start_minute = DAILY_IMPORT_WINDOW_START_HOUR * 60 + DAILY_IMPORT_WINDOW_START_MINUTE
            end_hour, end_minute = divmod(start_minute + DAILY_IMPORT_WINDOW_SECONDS // 60, 60)
            display_time = (
                f"{DAILY_IMPORT_WINDOW_START_HOUR:02d}:{DAILY_IMPORT_WINDOW_START_MINUTE:02d}"
                f"–{end_hour:02d}:{end_minute:02d}"
            )
        return self.async_show_form(
            step_id="schedule",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"run_time": display_time},
        )

    async def async_step_eso_2fa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="eso_2fa",
            menu_options={
                "update_imap": IMAP_CODE_LABEL,
                "manual_login": MANUAL_CODE_LABEL,
            },
        )

    async def async_step_update_imap(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_update_credentials("update_imap", user_input)

    def _manual_credentials(self) -> tuple[str, str]:
        data = self.config_entry.data
        return data[CONF_USERNAME], data[CONF_PASSWORD]

    async def _async_manual_login_complete(self, client: ESOClient) -> ConfigFlowResult:
        data = dict(self.config_entry.data)
        data.pop(CONF_IMAP, None)
        data.update({CONF_PASSWORD: client.password, CONF_MANUAL_2FA: True})
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        return self.async_create_entry(data={})

    async def _async_update_credentials(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        data = self.config_entry.data
        provider = data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
        stored_imap = data.get(CONF_IMAP)
        auth_type = data.get(CONF_AUTH_TYPE, DEFAULT_AUTH_TYPE)
        is_eso = provider == PROVIDER_ESO

        if user_input is not None:
            username = data[CONF_USERNAME]
            password = user_input.get(CONF_PASSWORD) or data[CONF_PASSWORD]
            imap = _build_imap_config(user_input, stored_imap) if is_eso else None
            if not is_eso:
                auth_type = user_input[CONF_AUTH_TYPE]
            if imap is not None and (not imap[CONF_USERNAME] or not imap[CONF_PASSWORD]):
                errors["base"] = "imap_required"
            else:
                client = _make_client(self.hass, provider, username, password, imap, auth_type)
                if error := await _validate_credentials(self.hass, client):
                    errors["base"] = error
            if not errors:
                new_data = {**data, CONF_PASSWORD: password}
                if is_eso:
                    new_data[CONF_IMAP] = imap
                    new_data.pop(CONF_MANUAL_2FA, None)
                else:
                    new_data[CONF_AUTH_TYPE] = auth_type
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                return self.async_create_entry(data={})

        if is_eso:
            schema = _imap_schema(stored_imap).extend({vol.Optional(CONF_PASSWORD): str})
        else:
            schema = vol.Schema({
                vol.Optional(CONF_PASSWORD): str,
                vol.Required(CONF_AUTH_TYPE, default=auth_type): _auth_type_selector(),
            })
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders={"username": data[CONF_USERNAME]},
        )


class ESOObjectSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a single ESO object (metering point)."""

    def __init__(self) -> None:
        self._discovered: list[dict] = []
        self._selected_id: str | None = None
        self._selected_name: str | None = None

    # ---- add an object -----------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()

        if not self._discovered:
            provider = entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
            client = _make_client(
                self.hass,
                provider,
                entry.data[CONF_USERNAME],
                entry.data[CONF_PASSWORD],
                entry.data.get(CONF_IMAP),
                auth_type=entry.data.get(CONF_AUTH_TYPE, DEFAULT_AUTH_TYPE),
                manual_2fa=entry.data.get(CONF_MANUAL_2FA, False),
            )
            try:
                self._discovered = await self.hass.async_add_executor_job(
                    client.discover_objects
                )
            except ESOManualCodeRequired:
                entry.async_start_reauth(self.hass)
                return self.async_abort(reason="manual_reauth_required")
            except ESOError as error:
                return self.async_abort(reason=_login_error(error))

        configured = {
            sub.unique_id
            for sub in entry.subentries.values()
            if sub.subentry_type == SUBENTRY_TYPE_OBJECT
        }
        addable = {
            obj[CONF_ID]: obj[CONF_NAME]
            for obj in self._discovered
            if obj[CONF_ID] not in configured
        }
        if not addable:
            return self.async_abort(reason="all_configured")

        if user_input is not None:
            self._selected_id = user_input[CONF_OBJECT]
            self._selected_name = addable[self._selected_id]
            return await self.async_step_settings()

        schema = vol.Schema({vol.Required(CONF_OBJECT): vol.In(addable)})
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        assert self._selected_id is not None
        if user_input is not None:
            obj = _object_from_settings(
                self._selected_id, user_input[CONF_NAME], user_input
            )
            return self.async_create_entry(
                title=obj[CONF_NAME], data=obj, unique_id=str(self._selected_id)
            )

        provider = self._get_entry().data.get(CONF_PROVIDER, DEFAULT_PROVIDER)
        schema = _settings_schema({CONF_NAME: self._selected_name}, provider)
        return self.async_show_form(
            step_id="settings",
            data_schema=schema,
            description_placeholders={"name": self._selected_name},
        )

    # ---- reconfigure an existing object ------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        current = dict(subentry.data)

        if user_input is not None:
            obj = _object_from_settings(
                current[CONF_ID], user_input[CONF_NAME], user_input
            )
            return self.async_update_and_abort(
                entry, subentry, title=obj[CONF_NAME], data=obj
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_settings_schema(current, entry.data.get(CONF_PROVIDER, DEFAULT_PROVIDER)),
            description_placeholders={"name": current.get(CONF_NAME, "")},
        )
