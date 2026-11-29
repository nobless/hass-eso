#!/usr/bin/env python3
"""Capture provider response shapes with synthetic examples from one meter.

Requires Python 3.11+, requests, and a trusted hass-eso checkout.
The report keeps endpoint templates, statuses, and coarse response shapes.
Credentials, identifiers, real dates and readings, and reading counts are omitted.
"""

import argparse
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta
from getpass import GetPassWarning, getpass
import importlib
import json
import logging
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import types
from unittest.mock import patch
from urllib.parse import urlsplit
import warnings
from zoneinfo import ZoneInfo


ESO = "mano.eso.lt"
WEB = "e.ignitis.lt"
API = "energy-smart-api.ignitis.lt"
PACKAGE = "_hass_eso_fixture_client"
VILNIUS = ZoneInfo("Europe/Vilnius")

STATIC_PATHS = {
    ESO: {"/", "/consumption", "/access-rights", "/user/login"},
    WEB: {"/", "/prisijungti", "/sutartis/energySmart/prisijungti"},
    API: {"/api/users/login", "/api/users/external/login", "/users/auth"},
}
TFA_PATH = "/user/login/tfa/{challenge}"
SWITCH_PATH = "/access-rights/{profile}/switch-to"
USAGE_PATH = "/api/v2/objects/usage/{object}/day"
FIXTURE_OBJECT_ID = 100001
SYNTHETIC_ADDRESS = "Example address"
SYNTHETIC_TIMESTAMP = "2020-01-02T00:00:00+02:00"
NUMERIC_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
SAFE_ERRORS = {
    "ESOAuthError", "ESOConnectionError", "ESOInvalidCode", "ESOManualCodeRequired",
    "ESOTwoFactorError", "ESOChallengeExpired", "ESOCodeFormError", "ESOIMAPError",
    "ESOLoginPageError", "ESORateLimitError", "InvalidURL",
}


def shape(value):
    """Describe the type using a fixed value, with no input text or numbers."""
    if value is None:
        return None
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return "redacted"
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    if isinstance(value, int):
        return 1
    if isinstance(value, float):
        return 1.25
    return None


def reading(value):
    if isinstance(value, str) and NUMERIC_TEXT.fullmatch(value.strip()):
        return "1.25"
    return shape(value)


def error_kind(error):
    name = type(error).__name__
    return name if name in SAFE_ERRORS else "capture_error"


def fields(mapping, **rules):
    if not isinstance(mapping, dict):
        return shape(mapping)
    return {key: transform(mapping[key]) for key, transform in rules.items() if key in mapping}


def items(value, transform):
    return [transform(item) for item in value] if isinstance(value, list) else shape(value)


def sample(value, transform):
    """Return one synthetic row at most, independent of the source count."""
    if isinstance(value, list) and value:
        return [transform(value[0])]
    return shape(value)


def placeholder(value, replacement):
    return replacement if isinstance(value, str) else shape(value)


def eso_dataset(dataset):
    if not isinstance(dataset, dict):
        return shape(dataset)
    key = dataset.get("key")
    replacement = "2020-01" if key == "stored" else "202001020000"
    return fields(
        dataset,
        key=lambda value: value if value in ("P+", "P-", "stored") else shape(value),
        record=lambda records: sample(
            records,
            lambda record: fields(
                record, date=lambda value: placeholder(value, replacement), value=reading
            ),
        ),
    )


def eso_command(command):
    if command["command"] == "update_build_id":
        return {
            "command": "update_build_id",
            **fields(
                command,
                old=lambda value: placeholder(value, "fixture-build-id"),
                new=lambda value: placeholder(value, "fixture-next-build-id"),
            ),
        }
    settings = fields(
        command,
        settings=lambda value: fields(
            value,
            eso_consumption_history_form=lambda form: fields(
                form,
                graphics_data=lambda graphics: fields(
                    graphics, datasets=lambda datasets: items(datasets, eso_dataset)
                ),
            ),
        ),
    )
    return {"command": "settings", **settings}


def endpoint(host, path):
    if path in STATIC_PATHS[host]:
        return path
    if host == ESO:
        if path == "/energy-report":
            return path
        if re.fullmatch(r"/objects/[0-9]+", path):
            return "/objects/{object}"
        if re.fullmatch(r"/objects/[0-9]+/leased-power-plant", path):
            return "/objects/{object}/leased-power-plant"
        if path.startswith("/user/login/tfa/"):
            return TFA_PATH
        if re.fullmatch(r"/access-rights/[^/]+/switch-to", path):
            return SWITCH_PATH
    if host == API and re.fullmatch(r"/api/v2/objects/usage/[^/]+/day", path):
        return USAGE_PATH
    return "/{other}"


def open_report(repo, provider, output):
    if output is not None:
        return open(
            output, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)
        )
    directory = repo / "capture-reports"
    directory.mkdir(mode=0o700, exist_ok=True)
    return NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=f"{provider}-", suffix=".json",
        dir=directory, delete=False,
    )


class Capture:
    def __init__(self, provider, auth):
        self.phase = "sign_in"
        self.object_id = None
        self.network_failed = False
        self.report = {
            "format": "hass-eso-fixtures-v2",
            "privacy": "Illustrative values only. Records, dates and identifiers are synthetic.",
            "provider": provider,
            "authentication": auth,
            "objects": [],
            "requests": [],
            "operations": [],
        }

    def response_hook(self, response, **kwargs):
        request = response.request
        url = urlsplit(request.url)
        path = endpoint(url.hostname, url.path)
        event = {
            "operation": self.phase,
            "method": request.method if request.method in ("GET", "POST") else "other",
            "host": url.hostname,
            "path": path,
            "status": response.status_code,
        }
        if self.object_id is not None:
            event["object"] = self.object_id
        if url.hostname == WEB:
            event["sets_session_cookie"] = self.ignitis.SSO_SESSION_COOKIE in response.cookies
        self.report["requests"].append(event)

        if response.is_redirect:
            return
        if (url.hostname == ESO and path == "/consumption" and request.method == "POST") or (
            url.hostname == API and path in {USAGE_PATH, "/api/users/login", "/api/users/external/login"}
        ):
            try:
                event["json"] = self.json_fixture(response.json(), url.hostname, path)
                return
            except ValueError:
                pass

        is_html = "html" in response.headers.get("Content-Type", "").lower()
        if url.hostname == ESO and is_html:
            html = response.text
            form = self.eso.FormParser()
            form.feed(html)
            objects = self.eso.SelectObjectsParser()
            objects.feed(html)
            event["html_features"] = {
                "form_id": form.get("form_id") if form.get("form_id") in {
                    "user_login_form", self.eso.TFA_FORM_ID, self.eso.CONSUMPTION_FORM_ID
                } else shape(form.get("form_id")),
                "has_login_form": "user_login_form" in getattr(
                    form, "form_ids", (form.get("form_id"),)
                ),
                "has_form_token": bool(form.get("form_token")),
                "has_form_build_id": bool(form.get("form_build_id")),
                "has_otp_build_id": bool(self.eso.ESOClient._extract_tfa_build_id(html)),
                "has_profile_switch": bool(self.eso.PROFILE_SWITCH_RE.search(html)),
                "has_objects": bool(objects.objects),
            }
        elif url.hostname == WEB and is_html:
            event["html_features"] = {
                "has_temp_user_data_id": bool(self.ignitis.SSO_TEMP_USER_DATAS_RE.search(response.text)),
            }
        else:
            event["body"] = "empty" if not response.content else ("html" if is_html else "other")

    def json_fixture(self, value, host, path):
        if host == ESO:
            if not isinstance(value, list):
                return shape(value)
            return [
                eso_command(command)
                for command in value
                if isinstance(command, dict) and command.get("command") in ("settings", "update_build_id")
            ]
        if path == USAGE_PATH:
            return fields(
                value,
                data=lambda data: sample(
                    data,
                    lambda record: fields(
                        record,
                        startTime=lambda value: placeholder(value, SYNTHETIC_TIMESTAMP),
                        consumed=reading,
                        supplied=reading,
                    ),
                ),
                exportBalance=lambda balance: fields(balance, balance=reading),
                error=shape,
            )
        return fields(
            value,
            token=lambda token: placeholder(token, "fixture-api-token"),
            user=lambda user: fields(
                user,
                objects=lambda objects: sample(
                    objects,
                    lambda obj: fields(
                        obj,
                        uoid=lambda value: (
                            FIXTURE_OBJECT_ID if type(value) is int
                            else placeholder(value, str(FIXTURE_OBJECT_ID))
                        ),
                        address=lambda address: placeholder(address, SYNTHETIC_ADDRESS),
                    ),
                ),
            ),
            error=shape,
        )

    def run(self, phase, action, *, object_id=None):
        self.phase = phase
        self.object_id = object_id
        self.network_failed = False
        event = {"name": phase}
        if object_id is not None:
            event["object"] = object_id
        self.report["operations"].append(event)
        first_request = len(self.report["requests"])
        try:
            result = action()
        except Exception as error:
            event["outcome"] = error_kind(error)
            print(f"  {phase}: {event['outcome']}", file=sys.stderr)
            return False, None
        requests = self.report["requests"][first_request:]
        if self.network_failed:
            event["outcome"] = "network_error"
        elif not requests:
            event["outcome"] = "no_response"
        elif any(request["status"] >= 400 for request in requests):
            event["outcome"] = "http_error"
        else:
            event["outcome"] = "ok"
        return event["outcome"] == "ok", result


def load_clients(repo, provider):
    directory = repo / "custom_components" / "eso"
    module = types.ModuleType(PACKAGE)
    module.__path__ = [str(directory.resolve())]
    sys.modules[PACKAGE] = module
    # Provider logs can include account details in older checkouts.
    logging.getLogger(PACKAGE).setLevel(logging.CRITICAL + 1)
    eso = importlib.import_module(f"{PACKAGE}.eso_client")
    ignitis = importlib.import_module(f"{PACKAGE}.ignitis_client") if provider == "ignitis" else None
    return eso, ignitis


def secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        return getpass(prompt)


def collect(args, capture, requests, first, last, now):
    provider_hosts = {ESO} if args.provider == "eso" else (
        {API} if args.provider == "ignitis-direct" else {API, WEB}
    )

    class CaptureSession(requests.Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False
            self.hooks["response"].append(capture.response_hook)
            sessions.callback(self.close)

        def send(self, request, **kwargs):
            url = urlsplit(request.url)
            if url.scheme != "https" or url.netloc not in provider_hosts:
                raise requests.exceptions.InvalidURL("Unexpected provider destination")
            try:
                return super().send(request, **kwargs)
            except requests.exceptions.RequestException as error:
                # Some history requests return an empty result after a network
                # exception. Keep that distinct from an HTTP 200 with no data.
                if error.response is None:
                    capture.network_failed = True
                raise

    print(f"Signing in to {args.provider}.")
    username = secret("Username or email: ").strip()
    password = secret("Password: ")
    start = datetime.combine(first, time.min, tzinfo=VILNIUS)
    end = datetime.combine(last, time.min, tzinfo=VILNIUS)
    is_eso = args.provider == "eso"

    with ExitStack() as sessions, patch.object(requests, "Session", CaptureSession):
        if is_eso:
            client = capture.eso.ESOClient(username, password, manual_2fa=True)
            ok, verified = capture.run("sign_in", client.begin_manual_login)
            if not ok:
                return False
            if not verified:
                code = secret("ESO email code: ").strip()
                ok, _ = capture.run("email_code", lambda: client.submit_manual_code(code))
                if not ok:
                    return False
            ok, objects = capture.run("discover_objects", client.discover_authenticated_objects)
        else:
            auth = args.provider.removeprefix("ignitis-")
            client = capture.ignitis.IgnitisClient(username, password, auth_type=auth)
            ok, objects = capture.run("sign_in_and_discover_objects", client.discover_objects)

        if not ok or not objects:
            if ok:
                print("The provider returned no metering objects.", file=sys.stderr)
            return False

        object_id = objects[0]["id"]
        alias = str(FIXTURE_OBJECT_ID)
        capture.report["objects"].append({"id": alias})
        print("Fetching data for one object.")
        actions = [
            ("weekly" if is_eso else "previous_day", lambda: client.fetch_dataset(object_id, now)),
        ]
        if is_eso:
            actions.append(("monthly_stored_energy", lambda: client.fetch_stored(object_id)))
        actions.append(("custom_range", lambda: client.fetch_dataset_range(object_id, start, end)))

        complete = True
        for phase, action in actions:
            ok, _ = capture.run(phase, action, object_id=alias)
            complete = complete and ok
        if is_eso:
            ok, details = capture.run(
                "object_details", lambda: client.fetch_object_details(object_id), object_id=alias
            )
            if ok and details:
                meter_number = details.get("meter_number")
                capture.report["operations"][-1]["fields_present"] = sorted(
                    key for key in details if key != "meter_number"
                )
                if meter_number:
                    ok, report = capture.run(
                        "energy_report", lambda: client.fetch_energy_report(meter_number),
                        object_id=alias,
                    )
                    if ok and report:
                        capture.report["operations"][-1]["fields_present"] = sorted(report)
                    complete = complete and ok
            else:
                complete = complete and ok
        return complete


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Example: python3 scripts/hass_eso_capture.py ignitis-direct",
    )
    parser.add_argument("provider", choices=("eso", "ignitis-direct", "ignitis-sso"))
    parser.add_argument(
        "--repo", type=Path, default=Path(__file__).resolve().parents[1],
        help="Path to your hass-eso checkout",
    )
    parser.add_argument("--date-from", type=date.fromisoformat, help="First custom day (YYYY-MM-DD)")
    parser.add_argument("--date-to", type=date.fromisoformat, help="Last custom day (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, help="New JSON file (default: a unique file in capture-reports/)")
    args = parser.parse_args()
    now = datetime.now(VILNIUS)
    yesterday = now.date() - timedelta(days=1)
    last = args.date_to or yesterday
    first = args.date_from or last - timedelta(days=1)
    if first > last or last > yesterday:
        parser.error("Custom dates must be ordered and end by yesterday in Europe/Vilnius.")
    if not (args.repo / "custom_components" / "eso" / "eso_client.py").is_file():
        parser.error("--repo must point to a hass-eso checkout.")
    try:
        import requests
    except ImportError:
        parser.error("Install requests with python3 -m pip install requests.")
    auth = "manual_email_code" if args.provider == "eso" else args.provider.removeprefix("ignitis-")
    provider = "eso" if args.provider == "eso" else "ignitis"
    capture = Capture(provider, auth)
    try:
        capture.eso, capture.ignitis = load_clients(args.repo, provider)
    except ImportError as error:
        parser.error(f"Could not load the provider clients ({type(error).__name__}).")
    try:
        report_file = open_report(args.repo, args.provider, args.output)
    except OSError as error:
        parser.error(f"Could not create the output file ({error.strerror}). Choose a new path with --output.")
    with report_file:
        try:
            complete = collect(args, capture, requests, first, last, now)
        except (KeyboardInterrupt, EOFError, GetPassWarning):
            print("\nCapture stopped before completion.", file=sys.stderr)
            complete = False
        except Exception as error:
            capture.report["error"] = error_kind(error)
            print(f"Capture stopped ({capture.report['error']}).", file=sys.stderr)
            complete = False
        capture.report["complete"] = complete
        json.dump(capture.report, report_file, indent=2, ensure_ascii=False, allow_nan=False)
        report_file.write("\n")
    print(f"Saved {'sanitized' if complete else 'partial sanitized'} report to {report_file.name}.")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
