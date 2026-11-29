"""Enforce the collector's allowlist using deliberately fake private values."""

from datetime import datetime
import json
import os
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import requests

from scripts import hass_eso_capture as collector


PRIVATE_ADDRESS = "Private test street, 42"
PRIVATE_DATE = "2094-09-30T23:00:00+03:00"
PRIVATE_ID = 78342418
PRIVATE_TOKEN = "private-test-token"
PRIVATE_READING = -39.813


def response(method, url, body, *, is_html=False):
    result = requests.Response()
    result.status_code = 200
    result.url = url
    result.request = requests.Request(
        method,
        url,
        headers={"Cookie": f"SID={PRIVATE_TOKEN}"},
        data={"secret": PRIVATE_TOKEN} if method == "POST" else None,
    ).prepare()
    result.headers["Content-Type"] = "text/html" if is_html else "application/json"
    result._content = (body if is_html else json.dumps(body)).encode()
    return result


class CapturePrivacyTests(TestCase):
    def assert_no_private_data(self, report):
        serialized = json.dumps(report, allow_nan=False)
        for value in (PRIVATE_ADDRESS, PRIVATE_DATE, PRIVATE_ID, PRIVATE_TOKEN, PRIVATE_READING):
            self.assertNotIn(str(value), serialized)

    def test_ignitis_export_replaces_identity_and_reduces_usage_to_one_fake_row(self):
        capture = collector.Capture("ignitis", "direct")
        capture.response_hook(
            response("POST", f"https://{collector.API}/api/users/login", {
                "token": PRIVATE_TOKEN,
                "user": {
                    "email": "private-test@example.invalid",
                    "objects": [
                        {"uoid": PRIVATE_ID, "address": PRIVATE_ADDRESS},
                        {"uoid": PRIVATE_ID + 1, "address": PRIVATE_ADDRESS},
                    ],
                },
            })
        )
        capture.response_hook(
            response(
                "GET",
                f"https://{collector.API}/api/v2/objects/usage/{PRIVATE_ID}/day"
                f"?dateFrom={PRIVATE_DATE}&token={PRIVATE_TOKEN}",
                {
                    "data": [
                        {"startTime": PRIVATE_DATE, "consumed": PRIVATE_READING, "supplied": "0"},
                        {"startTime": PRIVATE_DATE, "consumed": 0, "supplied": 0},
                    ],
                    "exportBalance": {"balance": PRIVATE_READING},
                    PRIVATE_TOKEN: PRIVATE_ADDRESS,
                },
            )
        )

        self.assert_no_private_data(capture.report)
        self.assertNotIn("private-test@example.invalid", json.dumps(capture.report))
        login, usage = capture.report["requests"]
        self.assertEqual(login["json"], {
            "token": "fixture-api-token",
            "user": {"objects": [{"uoid": 100001, "address": "Example address"}]},
        })
        self.assertEqual(usage["path"], collector.USAGE_PATH)
        self.assertEqual(usage["json"], {
            "data": [{
                "startTime": "2020-01-02T00:00:00+02:00",
                "consumed": 1.25,
                "supplied": "1.25",
            }],
            "exportBalance": {"balance": 1.25},
        })

    def test_empty_usage_is_kept_but_zero_balance_is_synthesized(self):
        capture = collector.Capture("ignitis", "direct")
        payload = {"data": [], "exportBalance": {"balance": 0}}
        self.assertEqual(
            capture.json_fixture(payload, collector.API, collector.USAGE_PATH),
            {"data": [], "exportBalance": {"balance": 1}},
        )

    def test_eso_scrubs_drupal_settings_commands_and_monthly_values(self):
        capture = collector.Capture("eso", "manual_email_code")
        capture.response_hook(response(
            "POST", f"https://{collector.ESO}/consumption", [
                {"command": "update_build_id", "new": PRIVATE_TOKEN},
                {"command": PRIVATE_TOKEN, "data": PRIVATE_ID},
                {"command": "settings", "settings": {
                    "account": {"name": PRIVATE_ADDRESS},
                    "eso_consumption_history_form": {
                        "graphics_data": {
                            "datasets": [{
                                "key": "stored",
                                "record": [
                                    {"date": "2094-09", "value": PRIVATE_READING, "id": PRIVATE_ID},
                                    {"date": "2094-10", "value": 0},
                                ],
                            }],
                        },
                    },
                }},
            ],
        ))

        self.assert_no_private_data(capture.report)
        self.assertNotIn("2094-", json.dumps(capture.report))
        commands = capture.report["requests"][0]["json"]
        self.assertEqual(commands[0], {"command": "update_build_id", "new": "fixture-next-build-id"})
        self.assertEqual(len(commands), 2)
        settings = commands[1]["settings"]
        self.assertEqual(list(settings), ["eso_consumption_history_form"])
        datasets = settings["eso_consumption_history_form"]["graphics_data"]["datasets"]
        self.assertEqual(datasets, [{"key": "stored", "record": [{"date": "2020-01", "value": 1.25}]}])

    def test_eso_html_yields_flags_without_ids_tokens_addresses_or_raw_markup(self):
        capture = collector.Capture("eso", "manual_email_code")
        capture.eso, capture.ignitis = collector.load_clients(Path.cwd(), "eso")
        html = (
            f'<input name="form_token" value="{PRIVATE_TOKEN}">'
            f'<input name="form_id" value="{PRIVATE_TOKEN}">'
            f'<select name="objects[]"><option value="{PRIVATE_ID}">'
            f"{PRIVATE_ADDRESS}</option></select>"
        )
        capture.response_hook(response(
            "GET", f"https://{collector.ESO}/user/login/tfa/{PRIVATE_TOKEN}?ticket={PRIVATE_TOKEN}",
            html, is_html=True,
        ))

        self.assert_no_private_data(capture.report)
        event = capture.report["requests"][0]
        self.assertEqual(event["path"], collector.TFA_PATH)
        self.assertEqual(event["html_features"], {
            "form_id": "redacted",
            "has_login_form": False,
            "has_form_token": True,
            "has_form_build_id": False,
            "has_otp_build_id": False,
            "has_profile_switch": False,
            "has_objects": True,
        })

    def test_collector_fetches_only_one_object_and_never_reports_user_inputs(self):
        capture = collector.Capture("ignitis", "direct")
        fake_client = MockIgnitisProvider(capture)
        capture.ignitis = fake_client
        now = datetime(2020, 1, 4, tzinfo=collector.VILNIUS)
        args = SimpleNamespace(provider="ignitis-direct")

        with patch.object(collector, "secret", side_effect=["private-test@example.invalid", PRIVATE_TOKEN]):
            self.assertTrue(collector.collect(args, capture, requests, now.date(), now.date(), now))

        self.assertEqual(fake_client.fetched, [str(PRIVATE_ID), str(PRIVATE_ID)])
        self.assertEqual(capture.report["objects"], [{"id": "100001"}])
        self.assert_no_private_data(capture.report)
        self.assertNotIn("private-test@example.invalid", json.dumps(capture.report))

    def test_unexpected_https_host_is_blocked_before_transport(self):
        capture = collector.Capture("ignitis", "direct")

        def discover_objects():
            return requests.Session().get(f"https://private.invalid/?token={PRIVATE_TOKEN}")

        client = SimpleNamespace(discover_objects=discover_objects)
        capture.ignitis = SimpleNamespace(IgnitisClient=lambda *args, **kwargs: client)
        args = SimpleNamespace(provider="ignitis-direct")
        now = datetime(2020, 1, 4, tzinfo=collector.VILNIUS)
        with (
            patch.object(collector, "secret", side_effect=["test@example.invalid", PRIVATE_TOKEN]),
            patch.object(requests.adapters.HTTPAdapter, "send") as send,
        ):
            self.assertFalse(collector.collect(args, capture, requests, now.date(), now.date(), now))

        send.assert_not_called()
        self.assertEqual(capture.report["operations"][0]["outcome"], "InvalidURL")
        self.assert_no_private_data(capture.report)

    def test_default_report_paths_are_unique_and_explicit_reports_are_exclusive(self):
        with TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            with collector.open_report(repo, "eso", None) as first:
                first_path = Path(first.name)
            with collector.open_report(repo, "eso", None) as second:
                self.assertNotEqual(second.name, str(first_path))
            self.assertEqual(first_path.parent, repo / "capture-reports")
            explicit = repo / "explicit.json"
            with collector.open_report(repo, "eso", explicit) as report:
                report.write("{}")
            with self.assertRaises(FileExistsError):
                collector.open_report(repo, "eso", explicit)
            self.assertEqual(explicit.read_text(), "{}")
            if os.name == "posix":
                self.assertEqual(S_IMODE(first_path.stat().st_mode), 0o600)
                self.assertEqual(S_IMODE(explicit.stat().st_mode), 0o600)


class MockIgnitisProvider:
    """Provide two fake objects without making any actual network requests."""

    def __init__(self, capture):
        self.capture = capture
        self.fetched = []

    def IgnitisClient(self, username, password, *, auth_type):
        return self

    def discover_objects(self):
        self.capture.report["requests"].append({"status": 200})
        return [{"id": str(PRIVATE_ID)}, {"id": str(PRIVATE_ID + 1)}]

    def fetch_dataset(self, object_id, *_):
        self.fetched.append(object_id)
        self.capture.report["requests"].append({"status": 200})

    fetch_dataset_range = fetch_dataset
