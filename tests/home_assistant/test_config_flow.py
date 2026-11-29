"""Config flow tests using Home Assistant and synthetic credentials."""

import json
from unittest.mock import Mock

from homeassistant import data_entry_flow
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER
from homeassistant.helpers import config_validation as cv
import probatio
from pytest_homeassistant.common import MockConfigEntry

from custom_components.eso import config_flow

ACCOUNT = "fixture@example.invalid"
PASSWORD = "fixture-eso-password"
MAIL_PASSWORD = "fixture-imap-password"
MAILBOX = {
    "username": "fixture-mail@example.invalid",
    "password": MAIL_PASSWORD,
    "host": "imap.example.invalid",
    "port": 993,
    "sender": "sender@example.invalid",
    "folder": "INBOX",
}
METER = {"id": "100001", "name": "Fixture meter"}


def assert_no_password_defaults(form):
    fields = probatio.to_field_list(form["data_schema"], custom_serializer=cv.custom_serializer)
    serialized = json.dumps(fields)
    assert PASSWORD not in serialized
    assert MAIL_PASSWORD not in serialized


async def test_ignitis_setup_discovers_meters_with_one_login(recorder_mock, hass, monkeypatch):
    discover = Mock(return_value=[METER])
    monkeypatch.setattr(config_flow.IgnitisClient, "discover_objects", discover)
    monkeypatch.setattr(
        config_flow.IgnitisClient, "check_password", Mock(side_effect=AssertionError)
    )
    account = await hass.config_entries.flow.async_init("eso", context={"source": SOURCE_USER})
    method = await hass.config_entries.flow.async_configure(
        account["flow_id"], {"provider": "ignitis", "username": ACCOUNT, "password": PASSWORD}
    )
    assert method["step_id"] == "ignitis_auth"
    assert_no_password_defaults(method)
    objects = await hass.config_entries.flow.async_configure(
        account["flow_id"], {"auth_type": "direct"}
    )
    assert objects["step_id"] == "objects"
    discover.assert_called_once()


async def test_ignitis_reauth_preserves_password_and_uses_update_listener(recorder_mock, hass, monkeypatch):
    entry = MockConfigEntry(
        domain="eso",
        unique_id=f"ignitis:{ACCOUNT}",
        data={"provider": "ignitis", "username": ACCOUNT, "password": PASSWORD, "auth_type": "direct"},
    )
    entry.add_to_hass(hass)
    updates = []

    async def listener(hass, entry):
        updates.append(entry.entry_id)

    entry.add_update_listener(listener)
    reload = Mock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    check = Mock(return_value=True)
    monkeypatch.setattr(config_flow.IgnitisClient, "check_password", check)
    form = await hass.config_entries.flow.async_init(
        "eso", context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}, data=entry.data
    )

    assert form["step_id"] == "ignitis_reauth"
    assert_no_password_defaults(form)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {"auth_type": "sso"})
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == PASSWORD and entry.data["auth_type"] == "sso"
    check.assert_called_once()
    await hass.async_block_till_done()
    assert updates == [entry.entry_id]
    reload.assert_not_called()


async def test_eso_options_requires_new_mail_password_on_host_change(recorder_mock, hass, monkeypatch):
    entry = MockConfigEntry(
        domain="eso",
        unique_id=ACCOUNT,
        data={"provider": "eso", "username": ACCOUNT, "password": PASSWORD, "imap": MAILBOX},
    )
    entry.add_to_hass(hass)
    check = Mock(return_value=True)
    failed_mailbox = Mock(side_effect=config_flow.ESOIMAPError("Test mailbox error"))
    monkeypatch.setattr(config_flow.ESOClient, "check_password", check)
    monkeypatch.setattr(config_flow.ESOClient, "check_mailbox", failed_mailbox)

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    initial = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": "update_imap"}
    )
    assert initial["step_id"] == "update_imap"
    assert_no_password_defaults(initial)

    result = await hass.config_entries.options.async_configure(
        menu["flow_id"], {"imap_username": MAILBOX["username"], "host": "other.example.invalid"}
    )
    assert result["errors"]["base"] == "imap_required"
    failed_mailbox.assert_not_called()

    result = await hass.config_entries.options.async_configure(menu["flow_id"], {})
    assert result["errors"]["base"] == "imap_failed"
    check.assert_not_called()
    assert_no_password_defaults(result)
    assert entry.data["imap"] == MAILBOX

    checked_mailbox = Mock()
    monkeypatch.setattr(config_flow.ESOClient, "check_mailbox", checked_mailbox)
    result = await hass.config_entries.options.async_configure(menu["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["password"] == PASSWORD
    assert entry.data["imap"] == MAILBOX
    checked_mailbox.assert_called_once()
    check.assert_called_once()


async def test_eso_manual_code_requests_and_resends_without_password_form(
    recorder_mock, hass, monkeypatch
):
    begin = Mock(return_value=False)
    verify = Mock()
    monkeypatch.setattr(config_flow.ESOClient, "begin_manual_login", begin)
    monkeypatch.setattr(config_flow.ESOClient, "submit_manual_code", verify)
    monkeypatch.setattr(config_flow.ESOClient, "discover_authenticated_objects", Mock(return_value=[METER]))
    account = await hass.config_entries.flow.async_init("eso", context={"source": SOURCE_USER})
    flow_id = account["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow_id, {"provider": "eso", "username": ACCOUNT, "password": PASSWORD}
    )
    form = await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_login"})
    assert form["step_id"] == "manual_code_menu"
    await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_otp"})
    begin.assert_called_once()
    blank = await hass.config_entries.flow.async_configure(flow_id, {})
    assert blank["step_id"] == "manual_code_menu"
    begin.assert_called_once()
    form = await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_resend"})
    assert form["step_id"] == "manual_code_menu" and begin.call_count == 2
    await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_otp"})
    form = await hass.config_entries.flow.async_configure(
        flow_id, {"code": "eso-resend-code"}
    )
    assert form["step_id"] == "manual_otp" and begin.call_count == 3
    verify.assert_not_called()
    result = await hass.config_entries.flow.async_configure(flow_id, {"code": "123456"})
    assert result["step_id"] == "objects"
    verify.assert_called_once_with("123456")


async def test_eso_corrected_password_stays_in_flow_until_code_passes(
    recorder_mock, hass, monkeypatch
):
    entry = MockConfigEntry(
        domain="eso",
        unique_id=ACCOUNT,
        data={"provider": "eso", "username": ACCOUNT, "password": PASSWORD, "manual_2fa": True},
    )
    entry.add_to_hass(hass)
    passwords = []

    def begin(client):
        passwords.append(client.password)
        if client.password == PASSWORD:
            raise config_flow.ESOAuthError("Fixture password rejected")
        return False

    monkeypatch.setattr(config_flow.ESOClient, "begin_manual_login", begin)
    verify = Mock(side_effect=[config_flow.ESOInvalidCode("Fixture code rejected"), None])
    monkeypatch.setattr(config_flow.ESOClient, "submit_manual_code", verify)
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", Mock())
    form = await hass.config_entries.flow.async_init(
        "eso", context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}, data=entry.data
    )
    flow_id = form["flow_id"]
    assert form["errors"]["base"] == "invalid_auth"
    corrected = "fixture-replacement"
    form = await hass.config_entries.flow.async_configure(flow_id, {"password": corrected})
    assert form["step_id"] == "manual_code_menu"
    await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_otp"})
    form = await hass.config_entries.flow.async_configure(flow_id, {"code": "111111"})
    assert form["errors"]["code"] == "invalid_otp"
    await hass.config_entries.flow.async_configure(flow_id, {})
    await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_resend"})
    await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "manual_otp"})
    assert passwords == [PASSWORD, corrected, corrected]
    assert entry.data["password"] == PASSWORD
    result = await hass.config_entries.flow.async_configure(flow_id, {"code": "222222"})
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == corrected
