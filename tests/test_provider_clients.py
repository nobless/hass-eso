"""Provider contract tests with synthetic samples based on sanitized captures."""

from contextlib import nullcontext
from datetime import datetime, timedelta
from imaplib import IMAP4
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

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
DATE_FROM = datetime(2020, 1, 2, tzinfo=eso.METER_TIMEZONE)
DATE_TO = datetime(2020, 1, 3, tzinfo=eso.METER_TIMEZONE)
REFERENCE_DATE = datetime(2020, 1, 4, tzinfo=eso.METER_TIMEZONE)
CONSUMPTION_URL = "https://mano.eso.lt/consumption"
CHALLENGE_URL = "https://mano.eso.lt/user/login/tfa/test-challenge"
# These fixtures are fully synthetic. No submitted provider data is stored here.
FIXTURES = Path(__file__).parent / "fixtures"
ESO_FIXTURE = json.loads((FIXTURES / "eso.json").read_text(encoding="utf-8"))
IGNITIS_FIXTURE = json.loads((FIXTURES / "ignitis.json").read_text(encoding="utf-8"))

def html_response(url, html, *, status=200):
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.encoding = "utf-8"
    response._content = html.encode()
    return response


def json_response(url, payload):
    response = html_response(url, json.dumps(payload))
    response.headers["Content-Type"] = "application/json"
    return response


def mock_session():
    session = Mock(spec=requests.Session)
    session.hooks = {"response": []}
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
        page = html_response(CONSUMPTION_URL, ESO_FIXTURE["consumption_html"])
        self.session.post.side_effect = [
            html_response(CHALLENGE_URL, ESO_FIXTURE["challenge_html"]),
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
        login = html_response("https://mano.eso.lt/", ESO_FIXTURE["login_rejected_html"])
        self.session.post.return_value = login
        self.session.get.return_value = login

        with self.assertRaises(eso.ESOAuthError):
            self.client.begin_manual_login()

        self.assertEqual(self.session.post.call_count, 1)

    def test_password_http_failures_are_classified_by_cause(self):
        for status, error in (
            (401, eso.ESOAuthError),
            (403, eso.ESOConnectionError),
            (429, eso.ESORateLimitError),
            (503, eso.ESOConnectionError),
        ):
            with self.subTest(status=status):
                self.session.post.return_value = html_response(eso.BASE_URL, "", status=status)
                with self.assertRaises(error) as raised:
                    self.client.begin_manual_login()
                self.assertIs(type(raised.exception), error)

    def test_unrecognized_http_200_page_does_not_blame_credentials(self):
        page = html_response(eso.BASE_URL, "<h1>Fixture maintenance page</h1>")
        self.session.post.return_value = page
        self.session.get.return_value = page
        with self.assertRaises(eso.ESOLoginPageError):
            self.client.begin_manual_login()

    def test_malformed_challenge_fails_password_validation(self):
        self.session.post.return_value = html_response(
            CHALLENGE_URL, ESO_FIXTURE["challenge_html"].replace("test-challenge-id", "")
        )
        with patch.object(self.client, "_new_session", return_value=nullcontext(self.session)):
            with self.assertRaises(eso.ESOCodeFormError):
                self.client.check_password()
        with self.assertRaises(eso.ESOCodeFormError):
            self.client.begin_manual_login()

    def test_challenge_accepts_valid_html_with_single_quotes(self):
        challenge = ESO_FIXTURE["challenge_html"].replace('"', "'")
        self.session.post.return_value = html_response(CHALLENGE_URL, challenge)
        with patch.object(self.client, "_new_session", return_value=nullcontext(self.session)):
            self.assertTrue(self.client.check_password())
        self.assertFalse(self.client.begin_manual_login())

    def test_bad_code_preserves_the_refreshed_challenge(self):
        challenge = ESO_FIXTURE["challenge_html"]
        renewed = challenge.replace("test-challenge-id", "test-renewed-id")
        self.session.post.side_effect = [
            html_response(CHALLENGE_URL, challenge),
            html_response(CHALLENGE_URL, renewed),
            html_response(CONSUMPTION_URL, ESO_FIXTURE["consumption_html"]),
        ]

        self.assertFalse(self.client.begin_manual_login())
        with self.assertRaises(eso.ESOInvalidCode) as raised:
            self.client.submit_manual_code("123456")
        self.assertIs(type(raised.exception), eso.ESOInvalidCode)
        self.client.submit_manual_code("234567")
        self.assertEqual(
            self.session.post.call_args.kwargs["data"]["form_build_id"], "test-renewed-id"
        )

    def test_expired_code_cannot_be_resubmitted(self):
        for expired_response in (
            html_response(CHALLENGE_URL, "", status=410),
            html_response(eso.BASE_URL, ESO_FIXTURE["login_rejected_html"]),
        ):
            with self.subTest(status=expired_response.status_code):
                self.session.post.reset_mock()
                self.session.post.side_effect = [
                    html_response(CHALLENGE_URL, ESO_FIXTURE["challenge_html"]),
                    expired_response,
                ]
                self.assertFalse(self.client.begin_manual_login())
                with self.assertRaises(eso.ESOChallengeExpired):
                    self.client.submit_manual_code("123456")
                with self.assertRaises(eso.ESOChallengeExpired):
                    self.client.submit_manual_code("123456")
                self.assertEqual(self.session.post.call_count, 2)

    def test_provider_failure_after_code_is_a_connection_error(self):
        self.session.post.side_effect = [
            html_response(CHALLENGE_URL, ESO_FIXTURE["challenge_html"]),
            html_response(eso.BASE_URL, "<h1>Fixture dashboard</h1>"),
        ]
        self.session.get.return_value = html_response(CONSUMPTION_URL, "", status=403)
        self.assertFalse(self.client.begin_manual_login())
        with self.assertRaises(eso.ESOConnectionError):
            self.client.submit_manual_code("123456")

    def test_expired_saved_session_requests_manual_reauth(self):
        self.session.get.return_value = html_response(eso.BASE_URL, "", status=401)
        with patch.object(self.client, "_load_session", return_value=True):
            with self.assertRaises(eso.ESOManualCodeRequired):
                self.client.login()
        self.session.post.assert_not_called()
        self.session.get.assert_called_once()

    def test_automatic_login_distinguishes_mailbox_failure_and_code_timeout(self):
        client = eso.ESOClient(USERNAME, PASSWORD, imap_config={"test": True})
        with patch.object(client, "_otp_watermark", side_effect=IMAP4.error("Fixture error")):
            with self.assertRaises(eso.ESOIMAPError):
                client.login()
        self.session.post.assert_not_called()

        self.session.post.return_value = html_response(CHALLENGE_URL, ESO_FIXTURE["challenge_html"])
        with (
            patch.object(client, "_otp_watermark", return_value=(b"1", 1)),
            patch.object(client, "_fetch_otp", return_value=None),
        ):
            with self.assertRaisesRegex(eso.ESOTwoFactorError, "Timed out"):
                client.login()

    def test_form_tokens_are_excluded_from_debug_logs(self):
        with self.assertNoLogs(f"{PROVIDERS}.form_parser", level="DEBUG"):
            self.client.form_parser.feed(ESO_FIXTURE["consumption_html"])

    def test_weekly_monthly_and_custom_requests_rotate_the_drupal_build_id(self):
        self.client.cookies = {"session": "test-session"}
        self.client.form_parser.feed(ESO_FIXTURE["consumption_html"])
        self.session.post.side_effect = [
            json_response(CONSUMPTION_URL, ESO_FIXTURE[view])
            for view in ("weekly", "monthly", "custom")
        ]

        self.assertEqual(
            self.client.fetch_dataset(OBJECT_ID, REFERENCE_DATE),
            {"P+": {DATE_FROM.timestamp(): 1.25}, "P-": {DATE_FROM.timestamp(): 0}},
        )
        self.assertEqual(self.client.fetch_stored(OBJECT_ID), {"2020-01": 0})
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
            (custom["other_start"], custom["other_end"]), ("2020-01-02", "2020-01-03")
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
            IGNITIS_FIXTURE["direct_login"],
        )
        self.session.get.return_value = json_response(
            f"https://energy-smart-api.ignitis.lt/api/v2/objects/usage/{OBJECT_ID}/day",
            IGNITIS_FIXTURE["empty_usage"],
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
            {"dateFrom": "2020-01-03", "dateTo": "2020-01-03", "interval": "hour"},
        )
        self.assertEqual(
            history.kwargs["params"],
            {"dateFrom": "2020-01-02", "dateTo": "2020-01-03", "interval": "hour"},
        )

    def test_empty_previous_day_does_not_prevent_historical_import(self):
        # Only the response sequence is observed. The fixture values are synthetic.
        usage_url = f"https://energy-smart-api.ignitis.lt/api/v2/objects/usage/{OBJECT_ID}/day"
        self.session.get.side_effect = [
            json_response(usage_url, IGNITIS_FIXTURE["empty_usage"]),
            json_response(usage_url, IGNITIS_FIXTURE["hourly_usage"]),
        ]
        client = ignitis.IgnitisClient(USERNAME, PASSWORD, auth_type="direct")
        client.token = TOKEN

        previous = client.fetch_dataset(OBJECT_ID, REFERENCE_DATE)
        self.assertEqual(previous, {"P+": {}, "P-": {}, "export_balance": 0})
        with self.assertLogs(ignitis.__name__, level="WARNING") as logs:
            historical = client.fetch_dataset_range(OBJECT_ID, DATE_FROM, DATE_FROM)
        self.assertTrue(any("partial days" in line for line in logs.output))

        first = DATE_FROM.timestamp()
        second = (DATE_FROM + timedelta(hours=1)).timestamp()
        self.assertEqual(
            historical,
            {
                "P+": {first: 1.25, second: 2.5},
                "P-": {first: 0, second: 0.5},
                "export_balance": 3,
            },
        )
        self.assertEqual(client.get_dataset(OBJECT_ID), historical)

        daily, backfill = self.session.get.call_args_list
        self.assertEqual(daily.args, (usage_url,))
        self.assertEqual(backfill.args, (usage_url,))
        self.assertEqual(
            backfill.kwargs["params"],
            {"dateFrom": "2020-01-02", "dateTo": "2020-01-02", "interval": "hour"},
        )

    def test_hourly_payload_preserves_numeric_readings_and_zero(self):
        data = ignitis.IgnitisClient.parse_dataset(IGNITIS_FIXTURE["hourly_usage"])
        first = DATE_FROM.timestamp()
        second = (DATE_FROM + timedelta(hours=1)).timestamp()
        self.assertEqual(
            data,
            {
                "P+": {first: 1.25, second: 2.5},
                "P-": {first: 0, second: 0.5},
                "export_balance": 3,
            },
        )

    def test_redirect_guard_allows_sso_callback_and_blocks_unknown_hosts(self):
        response = html_response("https://e.ignitis.lt/prisijungti", "", status=302)
        response.request = requests.Request("POST", response.url, data={"test": "fixture"}).prepare()
        response.headers["Location"] = "https://energy-smart-api.ignitis.lt/users/auth"
        ignitis._guard_redirect(response)
        response.headers["Location"] = "https://example.invalid/"
        with self.assertRaises(eso.ESOConnectionError):
            ignitis._guard_redirect(response)

    def test_backfill_stops_after_three_failures_but_empty_response_resets_count(self):
        client = ignitis.IgnitisClient(USERNAME, PASSWORD)
        end = DATE_FROM + timedelta(days=60)
        with (
            patch.object(client, "fetch", side_effect=[None, None, {}, None, None, None]) as fetch,
            patch.object(ignitis.time, "sleep"),
            self.assertLogs(ignitis.__name__) as logs,
        ):
            client.fetch_dataset_range(OBJECT_ID, DATE_FROM, end)
        self.assertEqual(fetch.call_count, 6)
        self.assertTrue(any("unattempted dates" in line for line in logs.output))

    def test_rate_limiting_propagates_from_login_and_usage(self):
        client = ignitis.IgnitisClient(USERNAME, PASSWORD)
        throttled = html_response("https://energy-smart-api.ignitis.lt/", "", status=429)
        throttled.headers["Retry-After"] = "900"
        self.session.post.return_value = throttled
        with self.assertRaises(eso.ESORateLimitError) as raised:
            client.login()
        self.assertEqual(raised.exception.retry_after, 900)
        self.session.get.return_value = throttled
        with self.assertRaises(eso.ESORateLimitError):
            client.fetch_dataset(OBJECT_ID, REFERENCE_DATE)

    def test_portal_rerender_without_session_cookie_rejects_login(self):
        login_form = IGNITIS_FIXTURE["portal_login_html"]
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


class ESOEnergyReportTests(TestCase):
    """Exercise report parsing using synthetic HTML and identifiers."""

    def setUp(self):
        self.html = """
            <select name="object"><option value="123">Synthetic meter</option></select>
            <select name="energy_report">
                <option value="old">Previous period</option>
                <option selected="selected" value="new">Synthetic period</option>
            </select>
            <tr><td>Objektui priskirta elektrinės galia</td><td><strong>4,5 kW</strong></td></tr>
            <div class="info-title">Gauta iš tinklo</div>
            <div class="info-value">1 234,500&nbsp;kWh</div>
            <div class="info-title">Atiduota į tinklą</div>
            <div class="info-value">0,000 kWh</div>
            <div class="info-title">Už atgautą energijos kiekį (per metus)</div>
            <div class="info-value"><strong>25,50 Eur</strong></div>
            <div class="info-title">Kiek kartų viršyta galia</div>
            <div class="info-value">0</div>
            <div class="info-title">Apskaičiuota kaupiklio talpa</div>
            <div class="info-value">7,5 kWh</div>
        """

    def test_period_localized_totals_and_optional_fields(self):
        self.assertEqual(eso.parse_energy_report(self.html, "123"), {
            "period": "Synthetic period",
            "consumed": 1234.5,
            "returned": 0.0,
            "net": -1234.5,
            "assigned_generation_kw": 4.5,
            "recovered_energy_eur_per_year": 25.5,
            "generation_limit_exceedances": 0.0,
            "estimated_battery_capacity_kwh": 7.5,
        })

    def test_wrong_meter_and_invalid_totals_are_rejected(self):
        self.assertEqual(eso.parse_energy_report(self.html, "456"), {})
        self.assertEqual(eso.parse_energy_report(self.html.replace("0,000 kWh", "missing"), "123"), {})

    def test_invalid_optional_value_does_not_hide_totals(self):
        report = eso.parse_energy_report(self.html.replace("7,5 kWh", "not available"), "123")
        self.assertEqual(report["consumed"], 1234.5)
        self.assertNotIn("estimated_battery_capacity_kwh", report)

    def test_estimate_inputs_headroom_savings_and_inclusive_dates(self):
        html = self.html.replace("Synthetic period", "2023 m. spalis – 2024 m. vasaris")
        html += """
            <tr><td>Objekto leistina generuoti galia</td><td>6,0 kW</td></tr>
            <div class="info-title">Pasiekta maksimali atidavimo į tinklą galia</div>
            <div class="info-value">5,5 kW</div>
            <div class="info-title">Atsiskaitymas pagamintomis kilovatvalandėmis (30%)</div>
            <div class="info-value">40,75 Eur</div>
            <div class="recommendation-text">Rekomenduojamas atsiskaitymo būdas: Atsiskaitymas už atgautą energijos kiekį</div>
            <div class="current-payment-method">Šiuo metu jums priskirtas atsiskaitymo būdas: Atsiskaitymas kilovatvalandėmis kiekiu pagal procentus</div>
            <p>Trūkstamos energijos kaštai apskaičiuojami pagal tarifą – 0,250 Eur/kWh.</p>
        """
        report = eso.parse_energy_report(html, "123")
        for key, expected in {
            "report_start_date": "2023-10-01",
            "report_end_date": "2024-02-29",
            "export_capacity_headroom_kw": 0.5,
            "estimated_annual_savings_eur": 15.25,
            "generated_energy_settlement_percent": 30,
            "shortfall_energy_rate_eur_per_kwh": 0.25,
        }.items():
            with self.subTest(key=key):
                self.assertEqual(report[key], expected)


class ESOObjectDetailsTests(TestCase):
    def test_supplier_logo_and_territory_without_action_labels(self):
        parser = eso.ObjectDetailsParser()
        parser.feed("""
            <tr class="object-row-territory"><td>Territory</td><td>Sample zone</td></tr>
            <tr class="object-row-provider"><td>Supplier</td><td><img alt="Sample supplier"></td></tr>
            <tr class="object-row-payment_method"><td>Method</td>
                <td>Sample method <a href="/change">Change method</a></td></tr>
            <tr class="object-row-tariff_plan"><td>Tariff</td><td>Sample tariff <span>?</span></td></tr>
            <tr class="object-row-address"><td>Address</td><td>Private fixture</td></tr>
        """)
        self.assertEqual(parser.details, {
            "territory": "Sample zone",
            "electricity_supplier": "Sample supplier",
            "payment_method": "Sample method",
            "tariff_plan": "Sample tariff",
        })

    def test_assigned_plants_keep_capacity_and_date_only(self):
        card = """
            <span class="object-body__bottom-blocks">
              <span class="bottom-block">
                <span class="value-title">Objektui priskirta galia, kW</span>
                <span class="bottom-block__value">4,25 kW</span>
              </span>
              <span class="bottom-block">
                <span class="value-title">Priskyrimo data</span>
                <span class="bottom-block__value">2020-01-02</span>
              </span>
            </span>
        """
        expected = {"assigned_capacity_kw": 4.25, "assigned_on": "2020-01-02"}
        self.assertEqual(eso.parse_assigned_plants("Synthetic address" + card * 2),
                         [expected, expected])


class ESOMonthlySummaryTests(TestCase):
    def test_portal_totals_and_comparisons_match_selected_object(self):
        html = """
            <select name="objects[]"><option value="123">Synthetic meter</option></select>
            <div>Šį mėnesį gauta iš tinklo <strong>120.125 kWh</strong></div>
            <div class="compare-stats-box__value">+4% <i></i></div>
            <div class="compare-stats-box__value">-8%</div>
            <div>Šį mėnesį atiduota į tinklą <strong>0 kWh</strong></div>
        """
        self.assertEqual(eso.parse_monthly_summary(html, "123"), {
            "consumed": 120.125,
            "returned": 0,
            "previous_month_percent": 4,
            "previous_year_percent": -8,
        })
        self.assertEqual(eso.parse_monthly_summary(html, "456"), {})
