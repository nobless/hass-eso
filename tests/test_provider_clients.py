"""Provider contract tests with synthetic samples based on sanitized captures."""

from datetime import datetime
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import UUID

import requests

# Import the HTTP clients without initializing the Home Assistant integration.
PROVIDERS = "_hass_eso_test_providers"
provider_package = ModuleType(PROVIDERS)
provider_package.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "eso")
]
sys.modules[PROVIDERS] = provider_package
eso = import_module(f"{PROVIDERS}.eso_client")
ignitis = import_module(f"{PROVIDERS}.ignitis_client")

USERNAME = "test@example.invalid"
PASSWORD = "test-password"
OBJECT_ID = "100001"
ADDRESS = "Test address"
TOKEN = "test-token"
DATE_FROM = datetime(2025, 11, 27, tzinfo=eso.METER_TIMEZONE)
DATE_TO = datetime(2025, 11, 28, tzinfo=eso.METER_TIMEZONE)
REFERENCE_DATE = datetime(2025, 11, 29, tzinfo=eso.METER_TIMEZONE)
CONSUMPTION_URL = "https://mano.eso.lt/consumption"
CHALLENGE_URL = "https://mano.eso.lt/user/login/tfa/test-challenge"
ESO_FORM = f"""
<input name="form_id" value="eso_consumption_history_form">
<input name="form_build_id" value="test-build-id">
<input name="form_token" value="test-form-token">
<select name="objects[]">
  <option value="{OBJECT_ID}">{ADDRESS}, 12345678</option>
</select>
"""
ESO_CHALLENGE = """
<form id="gpc-tfa-login-auth-form">
  <input name="form_id" value="gpc_tfa_login_auth_form">
  <input name="form_build_id" value="test-challenge-id">
</form>
"""
IGNITIS_EMPTY_USAGE = {"data": [], "exportBalance": {"balance": 0}}


def html_response(url, html):
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response.encoding = "utf-8"
    response._content = html.encode()
    return response


def json_response(url, payload):
    response = html_response(url, json.dumps(payload))
    response.headers["Content-Type"] = "application/json"
    return response


def drupal_readings(build_id, **series):
    return json_response(
        CONSUMPTION_URL,
        [
            {"command": "settings", "settings": {}},
            {"command": "update_build_id", "new": build_id},
            {
                "command": "settings",
                "settings": {
                    "eso_consumption_history_form": {
                        "graphics_data": {
                            "datasets": [
                                {
                                    "key": key,
                                    "record": [
                                        {"date": timestamp, "value": value}
                                        for timestamp, value in readings
                                    ],
                                }
                                for key, readings in series.items()
                            ]
                        }
                    }
                },
            },
        ],
    )


def mock_session():
    session = Mock(spec=requests.Session)
    session.cookies = requests.cookies.RequestsCookieJar()
    return session


class ESOClientTests(TestCase):
    def setUp(self):
        self.session = mock_session()
        patcher = patch.object(eso.ESOClient, "_new_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = eso.ESOClient(USERNAME, PASSWORD, manual_2fa=True)

    def test_manual_code_unlocks_object_discovery(self):
        page = html_response(CONSUMPTION_URL, ESO_FORM)
        self.session.post.side_effect = [
            html_response(CHALLENGE_URL, ESO_CHALLENGE),
            page,
        ]
        self.session.get.side_effect = [page, page]

        self.assertFalse(self.client.begin_manual_login())
        self.client.submit_manual_code("123456")
        self.assertEqual(
            self.client.discover_authenticated_objects(),
            [{"id": OBJECT_ID, "name": ADDRESS}],
        )
        otp_request = self.session.post.call_args
        self.assertEqual(otp_request.args[0], CHALLENGE_URL)
        self.assertEqual(otp_request.kwargs["data"]["code"], "123456")
        self.assertEqual(otp_request.kwargs["data"]["form_build_id"], "test-challenge-id")

    def test_rejected_credentials_can_return_http_200(self):
        login = html_response("https://mano.eso.lt/", '<input name="form_id" value="login">')
        self.session.post.return_value = login
        self.session.get.return_value = login

        with self.assertRaises(eso.ESOAuthError):
            self.client.begin_manual_login()

        self.assertEqual(self.session.post.call_count, 1)

    def test_weekly_monthly_and_custom_requests_rotate_the_drupal_build_id(self):
        self.client.cookies = {"session": "test-session"}
        self.client.form_parser.feed(ESO_FORM)
        self.session.post.side_effect = [
            drupal_readings(
                "test-weekly-id",
                **{"P+": [("202511270000", 1.25)], "P-": [("202511270000", 0)]},
            ),
            drupal_readings("test-monthly-id", stored=[("2025-11", 0)]),
            drupal_readings(
                "test-custom-id",
                **{
                    "P+": [("202511280000", 2.5), ("202511270000", 0)],
                    "P-": [("202511270000", 0), ("202511280000", 0)],
                },
            ),
        ]

        self.assertEqual(
            self.client.fetch_dataset(OBJECT_ID, REFERENCE_DATE),
            {"P+": {DATE_FROM.timestamp(): 1.25}, "P-": {DATE_FROM.timestamp(): 0}},
        )
        self.assertEqual(self.client.fetch_stored(OBJECT_ID), {"2025-11": 0})
        history = self.client.fetch_dataset_range(OBJECT_ID, DATE_FROM, DATE_TO)
        self.assertEqual(
            list(history["P+"].items()),
            [(DATE_FROM.timestamp(), 0), (DATE_TO.timestamp(), 2.5)],
        )
        self.assertEqual(self.client.form_parser.get("form_build_id"), "test-custom-id")

        weekly, monthly, custom = [call.kwargs["data"] for call in self.session.post.call_args_list]
        self.assertEqual((weekly["period"], weekly["display_type"]), ("week", "hourly"))
        self.assertEqual((monthly["period"], monthly["display_type"]), ("year", "monthly"))
        self.assertEqual(monthly["stored_energy"], 1)
        self.assertEqual(history["P-"], {DATE_FROM.timestamp(): 0, DATE_TO.timestamp(): 0})
        self.assertEqual(custom["period"], "other")
        self.assertEqual(
            (custom["other_start"], custom["other_end"]), ("2025-11-27", "2025-11-28")
        )
        self.assertEqual(
            [weekly["form_build_id"], monthly["form_build_id"], custom["form_build_id"]],
            ["test-build-id", "test-weekly-id", "test-monthly-id"],
        )


class IgnitisClientTests(TestCase):
    def setUp(self):
        self.session = mock_session()
        patcher = patch.object(ignitis.requests, "Session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_direct_login_with_empty_daily_and_custom_usage(self):
        self.session.post.return_value = json_response(
            "https://energy-smart-api.ignitis.lt/api/users/login",
            {"token": TOKEN, "user": {"objects": [{"uoid": int(OBJECT_ID), "address": ADDRESS}]}},
        )
        self.session.get.return_value = json_response(
            f"https://energy-smart-api.ignitis.lt/api/v2/objects/usage/{OBJECT_ID}/day",
            IGNITIS_EMPTY_USAGE,
        )
        client = ignitis.IgnitisClient(USERNAME, PASSWORD, auth_type="direct")

        self.assertEqual(client.discover_objects(), [{"id": OBJECT_ID, "name": ADDRESS}])
        self.assertEqual(
            client.fetch_dataset(OBJECT_ID, REFERENCE_DATE),
            {"P+": {}, "P-": {}, "export_balance": 0},
        )
        with self.assertLogs(ignitis.__name__, level="WARNING") as logs:
            self.assertEqual(
                client.fetch_dataset_range(OBJECT_ID, DATE_FROM, DATE_TO),
                {"P+": {}, "P-": {}, "export_balance": 0},
            )
        self.assertTrue(any("is incomplete" in line for line in logs.output))

        daily, history = self.session.get.call_args_list
        self.assertEqual(
            urlsplit(daily.args[0]).path, f"/api/v2/objects/usage/{OBJECT_ID}/day"
        )
        self.assertEqual(daily.kwargs["headers"]["X-API-KEY"], TOKEN)
        self.assertEqual(
            daily.kwargs["params"],
            {"dateFrom": "2025-11-28", "dateTo": "2025-11-28", "interval": "hour"},
        )
        self.assertEqual(
            history.kwargs["params"],
            {"dateFrom": "2025-11-27", "dateTo": "2025-11-28", "interval": "hour"},
        )

    def test_portal_rerender_without_session_cookie_rejects_login(self):
        temp_user_data_id = UUID(int=42)
        login_form = f"<form>tempUserDatasId={temp_user_data_id}</form>"
        self.session.get.return_value = html_response(
            "https://e.ignitis.lt/sutartis/energySmart/prisijungti", login_form
        )
        self.session.post.return_value = html_response(
            "https://e.ignitis.lt/prisijungti", login_form
        )
        client = ignitis.IgnitisClient(USERNAME, PASSWORD, auth_type="sso")

        with self.assertRaises(eso.ESOAuthError):
            client.discover_objects()

        self.assertEqual(self.session.post.call_count, 1)
        self.assertEqual(urlsplit(self.session.post.call_args.args[0]).path, "/prisijungti")
        self.assertIsNone(client.token)
