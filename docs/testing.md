# Provider testing

The provider tests run offline with mocked HTTP. They require Python 3.11 or
later and `requests`. You can run them without installing Home Assistant or
using a provider account.

```bash
git clone https://github.com/nobless/hass-eso.git
cd hass-eso
python3 -m venv .venv
source .venv/bin/activate
python -m pip install requests
python -m unittest discover -s tests -v
```

If you already cloned the fork, update that checkout with `git pull --ff-only`
and run the commands from its root. For a focused run, select a test module.

```bash
python -m unittest discover -s tests -p test_provider_clients.py -v
python -m unittest discover -s tests -p test_capture_privacy.py -v
```

## Home Assistant integration tests

GitHub Actions runs the offline suite and the Home Assistant suite on Core
2026.11.3 and 2026.12.0b2. The integration tests use real config flows and a
temporary SQLite Recorder with synthetic provider responses. They cover
Ignitis setup and reauthentication, password defaults and IMAP validation,
recovery across reloads and throttling, repeated backfills, missing prices,
and the 23- and 25-hour meter days when clocks change.

Use Python 3.14.2 or newer for these Home Assistant versions. In a separate
test environment, install matching Core and pytest plugin versions.

```bash
python3.14 -m venv .venv-ha
source .venv-ha/bin/activate
python -m pip install 'homeassistant==2026.11.3' 'pytest-homeassistant==2026.11.3' requests
python -m pytest -q
```

To test the beta, use a separate environment and replace both version pins with
`2026.12.0b2`. The offline tests above still need only Python and requests.

## Fixtures and coverage

**The committed fixtures are fully synthetic and anonymous.** The examples
were written from scratch using public endpoint contracts and observed response
shapes. They contain made-up account and meter identifiers, tokens, addresses,
timestamps and readings. They contain no original account data, HTML, usage
patterns, or copies of submitted captures. The non-empty Ignitis example is
synthetic too.

| Fixture | Cases |
| --- | --- |
| [ESO](../tests/fixtures/eso.json) | Email-code challenge, HTTP 200 with a rejected login, object discovery, weekly and custom-range readings, rotating form IDs, and monthly stored energy |
| [Ignitis](../tests/fixtures/ignitis.json) | Direct login, HTTP 200 with an empty usage list and valid zero export balance, synthetic hourly data with numeric and numeric-string values, and portal login rerendered without a session cookie |

The collector tests inject fabricated private values into response bodies,
HTML, request parameters, and headers. They also check the output file policy,
the single-object limit, and that the collector blocks unrecognized destinations.

## Capture a response shape locally

Only this step uses live credentials. Run it in a terminal with the same virtual
environment active. Choose the provider and login method you want to diagnose.

```bash
# ESO with the emailed code
python scripts/hass_eso_capture.py eso

# Ignitis Direct (Energy Smart API)
python scripts/hass_eso_capture.py ignitis-direct

# Ignitis Self sign portal
python scripts/hass_eso_capture.py ignitis-sso
```

The collector prompts locally for the username, password, and ESO email code
when needed. It hides the prompt input and uses one meter per run. It uses the
same clients as the integration over HTTPS to the configured provider hosts.
It uses no mailbox access and saves no login session. The script prints the path
to a uniquely named JSON report under the Git-ignored `capture-reports/`
directory. You can specify a different new path with `--output`. An existing
file is rejected, and failed sign-ins produce partial reports.

The custom-range request defaults to the last two completed days in
Europe/Vilnius. If Ignitis returns empty usage, choose dates for which Energy
Smart shows readings. Replace the example dates with the period you want to
sample.

```bash
python scripts/hass_eso_capture.py ignitis-direct \
  --date-from 2024-01-01 --date-to 2024-01-07
```

The report keeps endpoint templates, HTTP statuses, operation outcomes and a
small allowlist of response fields. It replaces IDs, addresses, tokens, usage
dates, balances and values with fixed examples. A non-empty reading array
becomes one synthetic row, and an empty array remains empty. Exact readings,
totals, signs, zero patterns, row counts, request parameters and raw HTML are
omitted. A numeric zero in a live response can therefore appear as a nonzero
placeholder. The report is for response-shape debugging and carries diagnostic
metadata such as the selected provider and whether a login or readings request
completed. Review the report before sharing it. Keep live captures and raw
responses out of Git.

`complete: true` means the collector completed its operations. An HTTP 200 with
an empty usage list can be a successful request with no readings published for
that window. A portal credential POST that returns HTTP 200 without a session
cookie or callback can still be an unsuccessful sign-in. Check the individual
operation outcomes and request statuses when diagnosing a partial report.

ESO's error codes distinguish a rejected sign-in, an unexpected provider page,
a missing email-code form, a discarded challenge, throttling, and mailbox
failures. A wrong code can be retried in the same challenge when ESO provides
one. If the challenge ends, Home Assistant returns to the request form and
sends a new code only when you submit it.

## Add a regression test

1. Use a capture to identify the minimum response shape or status that reproduces
   the behavior. Create a fresh example with invented IDs, dates and values.
2. Add the synthetic example to the appropriate JSON file under
   `tests/fixtures/`. Keep genuine edge cases such as an empty list, a valid
   zero, a missing field or a rejected login. Use small synthetic inputs so the
   expected behavior is easy to see.
3. In `tests/test_provider_clients.py`, mock the HTTP response and call the
   provider method the integration uses. Assert the result that matters. For
   example, an empty usage response should yield empty hourly series and can
   still carry a valid balance.
4. For any collector change, add a case to `tests/test_capture_privacy.py` with
   invented private input. Assert that both the structure and redaction are
   correct. Check request metadata and unknown keys as well as known JSON data.
5. Run the full suite above. Review the staged diff for personal data, raw
   provider payloads, exact meter data, credentials and session identifiers.

### Backfill costs independently

After historical prices become available, run the Home Assistant action
`eso.backfill_cost` with `date_from` and `date_to`. Optionally select a
configuration entry. The action uses the meter's recorded hourly consumption and
configured price entity to fill missing cost hours. It does not contact the
energy provider. The log reports any hours that still lack a price.

ESO captures also probe the object details and energy report for the first meter.
They record only recognized field names, using a placeholder in object URLs.
The report parser tests use synthetic HTML, meter identifiers, periods and values.
