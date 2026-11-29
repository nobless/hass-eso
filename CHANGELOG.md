# Changelog

## 1.4.1

### Added

- **Ignitis total energy returned.** The meter device now shows cumulative grid export in kWh from imported history when **Track returned energy** is enabled. The label is available in English and Lithuanian.
- **Ignitis import diagnostics.** Debug logs now show the number of hourly rows in the provider response, making it easier to distinguish an empty response from rejected readings.

### Fixed

- **Ignitis retry timing.** Pressing **Import now** again while readings for the same day are still missing preserves the pending automatic retry and its retry count. A regression test covers repeated manual imports.
- **Schedule time picker.** The picker now shows the saved time or the provider default. Ignitis shows **10:30**. For ESO, **05:10** is the start of its **05:10–07:10** default window. Turn off **Use provider default time** to set a fixed time. All times are Lithuanian local time.

### Documentation

- Added README credits for the original author, upstream contributors, and fork maintainer.

## 1.4.0

This fork release is compared with [algirdasc/hass-eso at `5969af1`](https://github.com/algirdasc/hass-eso/commit/5969af16786d9af87b68dd9c79f2cfb22730c851). The upstream baseline already supports ESO and Ignitis, Ignitis self-service sign-in and date-range backfill, an ESO stored-energy sensor, and local brand assets. This release extends those features and adds new account, meter, and reporting controls.

### Accounts and sign-in

- Account entries display the provider beside the email address. Existing entries using the email as their title gain the provider suffix when loaded. User-defined titles are preserved.
- ESO supports manual entry of its emailed one-time code as well as automatic retrieval via IMAP. The manual flow opens the code form directly, with a **Resend code** button on that form.
- Setup and reauthentication reuse the password already supplied. A corrected ESO password remains in the pending flow until code verification succeeds.
- ESO sign-in distinguishes rejected credentials, unavailable or expired code forms, connectivity failures, and throttling. Automatic code retrieval verifies IMAP TLS, uses an isolated session, and matches the email to the active login.
- Ignitis setup reuses the supplied password when selecting direct or self-service sign-in, discovers meters with one setup sign-in, and validates portal redirects. Reauthentication reloads the entry once.

### Meter devices and controls

- Each metering object has a Home Assistant device with **Import now**, import status, and its readings. Manual import runs for the associated account. A new account starts its first import in the background.
- Meter devices show the latest hourly consumed and returned energy, cumulative imported consumption, and current-month totals calculated from imported readings. The cumulative value covers imported history and can differ from the physical meter's lifetime register.
- Stored energy is shown for eligible ESO meters. Ignitis can expose its current export balance, with an export-balance setting specific to Ignitis.
- Shorter sensor labels omit addresses and internal object numbers. Existing entity and statistics identifiers are retained where applicable, and accounts with overlapping object identifiers receive separate identifiers.

### ESO portal and annual report

- ESO meter devices link directly to their object pages. Meter diagnostics include tariff, supplier, meter type, voltage, power limits, settlement information, and assigned plant capacities and assignment dates.
- Separate monthly portal sensors show ESO's own grid consumption and export totals. When available, consumption also includes the portal's previous-month and prior-year comparisons.
- Annual report sensors show grid consumption, grid export, net export, and the report period. Additional diagnostics include generation limits, peak export, capacity headroom, utilization, limit exceedances, settlement methods, estimated annual savings, and estimated battery capacity and backup time.
- Report attributes include the applicable dates, annual settlement cost estimates, calculation inputs, ESO recommendations, and the last successful refresh time. Estimates reflect the portal report's period and assumptions.
- **Refresh ESO report** fetches the meter details and report without running an energy import. The integration verifies that the selected portal object matches the configured meter. Availability depends on ESO exposing that object's data on the default portal view.

### Scheduling and language

- **Account settings → Import schedule** sets the energy import interval (1–7 days, daily by default) and an optional Lithuanian local run time. Without a custom time, the form shows the ESO default window of 05:10–07:10 or the Ignitis default time of 10:30.
- ESO report and meter details refresh on the first regular import after the configured interval (1–30 days, 7 by default). The meter's **Diagnostic** section shows the next energy import and, for ESO, the next planned report refresh.
- Lithuanian translations cover the integration's forms, settings, actions, and entity labels. Home Assistant uses English where a translation is missing.

### Import, backfill, and reliability fixes

- Fixed an ESO custom-range backfill crash. Historical imports rebuild affected cumulative Recorder totals and skip unchanged rows where supported.
- Normalized meter timestamps and daylight-saving hours. Invalid readings are skipped while genuine zero readings are retained. Ignitis checks for complete daily coverage and recovers missing days with targeted, grouped requests.
- Account imports serialize access to provider sessions and Recorder statistics, including when a caller cancels. Failed imports report incomplete status and can retry. Ignitis honors provider throttling and preserves pending days for later recovery.
- Meter history loads in the background after Home Assistant starts. Recorder synchronization and meter history waits are bounded to limit the effect of a slow database.
- Cost imports use hourly historical prices and report missing tariffs separately from missing energy. **Backfill cost from Recorder** can fill cost history from existing energy statistics without contacting the provider.
- Provider logs summarize outcomes and redact sensitive response and authentication material.

### Tests and upgrade

- Added synthetic provider fixtures, parser and privacy regression tests, and Home Assistant Core integration tests. CI covers stable and beta Home Assistant Core.
- The [testing guide](docs/testing.md) covers offline tests and sanitized ESO and Ignitis captures. The [README](README.md) documents Marketplace installation and HACS migration.
- Update the integration files and restart Home Assistant. Existing accounts and meters can continue to use their saved configuration.
