# Global Ship Traffic Tracker MVP

This project produces a daily report for 12 major maritime passages and 32 major ports. It writes normalized observations to SQLite, calculates complete-window 7-day and 30-day comparisons, creates a management workbook, renders a timestamped map screenshot, and can deliver both to Google Sheets and Drive.

## What the free version measures

The live public adapter uses IMF PortWatch aggregate data:

- daily port activity;
- daily chokepoint transit activity;
- tanker, dry-bulk, container, general-cargo, and Ro-Ro breakdowns when supplied;
- historical trends and backfills.

PortWatch does **not** expose live individual vessel positions. Exact counts of ships at berth, at anchor, or waiting outside a port remain marked `UNAVAILABLE` until a licensed vessel-level AIS adapter is added. Missing values are never converted to zero.

## Quick start — offline verified demo

Python 3.11+ and Node.js are required. Install the Node packages, then run:

```powershell
npm install
$env:PYTHONPATH = "src"
python -m ship_traffic.cli run `
  --provider fixture `
  --date 2026-07-25 `
  --output-dir artifacts/demo
```

The deterministic fixture generates 45 days of data, a SQLite database, CSV extracts, a six-tab workbook, an HTML map, and a 1440×900 PNG screenshot.

## Live PortWatch run

```powershell
$env:PYTHONPATH = "src"
python -m ship_traffic.cli run `
  --provider portwatch `
  --date 2026-07-25 `
  --history-days 45 `
  --output-dir artifacts/live
```

PortWatch commonly publishes with several days of processing lag. The pipeline automatically selects the latest date with complete coverage across all configured areas, falling back to the date with the best available coverage.

## Interactive dashboard

The first sheet is a one-page management dashboard. Use the dropdowns for:

- area type (`Strait` or `Port`);
- region; and
- a specific strait or port.

A specific-area selection overrides the type and region filters. The dashboard updates the headline activity, 7-day and 30-day averages, percentage variances, vessel-category mix, and trend chart.

The dashboard also includes:

- a priority-location comparison chart controlled by checkboxes;
- a current-conditions table for all tracked locations;
- data-quality and source-freshness indicators; and
- hidden support tabs that keep the visible workbook compact.

## Interactive world map

`apps_script/Code.gs` and `apps_script/ShippingMap.html` add a `Shipping Map`
menu to the native Google Sheet. The map supports region, area-type, and
location filters. Hovering a marker shows the latest activity, 7-day average,
30-day average, variance, data date, and quality status.

For a one-time installation:

1. Open the spreadsheet in Google Sheets and choose **Extensions → Apps Script**.
2. Copy `apps_script/Code.gs` into `Code.gs`.
3. Add an HTML file named `ShippingMap` and copy `apps_script/ShippingMap.html`.
4. Save, select `onOpen`, click **Run**, and approve the requested spreadsheet
   permission.
5. Reload the spreadsheet and choose **Shipping Map → Open world map**.

Official data surfaces:

- https://portwatch.imf.org/
- https://services9.arcgis.com/weJ1QsnbMYJlCHdG/ArcGIS/rest/services/Daily_Ports_Data/FeatureServer/0
- https://services9.arcgis.com/weJ1QsnbMYJlCHdG/ArcGIS/rest/services/Daily_Chokepoints_Data/FeatureServer/0

## Google Sheets and Drive

1. Create a Google Cloud service account.
2. Enable the Google Sheets API and Google Drive API.
3. Download its JSON key and store it outside the repository.
4. Create a Drive folder and share it with the service-account email.
5. If updating an existing spreadsheet, share that spreadsheet with the same email.
6. Install the optional Python packages:

   ```powershell
   pip install .[google]
   ```

7. Set:

   ```powershell
   $env:GOOGLE_SERVICE_ACCOUNT_FILE = "C:\secure\ship-traffic-service-account.json"
   $env:GOOGLE_DRIVE_FOLDER_ID = "your-folder-id"
   $env:GOOGLE_SPREADSHEET_ID = "your-spreadsheet-id"
   ```

8. Add `--google` to the run command.

If `GOOGLE_SPREADSHEET_ID` is empty, the job creates a spreadsheet. The service account owns it, so share or move it according to your organization’s Drive policy.

## Schedule

`cloudrun/deploy.ps1` builds a Cloud Run Job and creates a Cloud Scheduler trigger at `00:00 UTC`, which is `08:00 Asia/Kuala_Lumpur` throughout the year.

The Codex desktop automation supplied with this project also runs daily at 08:00 MYT. Because that schedule runs locally, the computer and Codex automation host must be available at the scheduled time. Use the Cloud Run deployment for a fully unattended cloud schedule.

## Recommended unattended deployment: GitHub Actions

`.github/workflows/daily-ship-traffic.yml` runs at `00:00 UTC`, or 08:00 Malaysia time. It:

1. downloads the latest IMF PortWatch observations;
2. selects the latest date with complete configured-area coverage;
3. compares that date with the last successfully delivered date in the dashboard;
4. updates the traffic tabs and Drive screenshot only when the observation date advances;
5. records every attempt in `Run_Log` and retains the latest 90 Malaysia calendar days;
6. retains diagnostic artifacts for 14 days; and
7. posts a GitHub issue notification only when a new observation date is published.

Create a public GitHub repository and add these encrypted repository secrets:

- `GOOGLE_SERVICE_ACCOUNT_JSON`: the complete service-account JSON used by the rainfall tracker;
- `GOOGLE_SPREADSHEET_ID`: the native dashboard spreadsheet ID; and
- `GOOGLE_DRIVE_FOLDER_ID`: the folder used for dated screenshots.

Share both the native Google Sheet and its Drive folder with the service-account email as Editor. Keep the `Daily ship traffic update alerts` issue open and subscribed. GitHub then delivers the completion mention according to your GitHub web, mobile, and email notification settings.

When PortWatch has not published a later observation date, the workflow succeeds
silently. It adds a `no_new_data` entry to `Run_Log`, but it does not rewrite the
traffic report, replace the screenshot, or add an issue comment. Same-date
provider revisions are intentionally ignored.

The scheduled GitHub run sets `SHIP_TRAFFIC_SKIP_WORKBOOK=1`. It updates the native Google Sheet directly, while the local build continues to produce a standalone Excel workbook for download and archiving.

Before deployment:

- create the Artifact Registry repository named `ship-traffic`;
- store the service-account JSON in Secret Manager and mount it into the job;
- configure `GOOGLE_DRIVE_FOLDER_ID` and `GOOGLE_SPREADSHEET_ID` as job environment variables;
- review IMF terms for your intended use.

## Configuration

Edit `config/areas.json` to change tracked areas. The tracker supports up to 50
locations and limits the priority comparison set to 16, keeping the Sheet
responsive as coverage expands. `source_name` is matched unambiguously against
the live PortWatch database at runtime, avoiding brittle hard-coded PortWatch
IDs.

Use `scripts/preflight_expansion.py` before adding candidates. It validates
source coverage and rejects missing or ambiguous PortWatch matches instead of
silently substituting a different port or chokepoint.

## Tests

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests
```

The core runtime intentionally uses only the Python standard library. Google delivery is optional.

## Provider extension

Implement `Provider.fetch()` in `src/ship_traffic/providers.py` for a licensed AIS feed. A vessel-level adapter should:

- retain the latest valid position at the snapshot time;
- reject stale positions;
- apply berth, anchorage, and waiting-area geofences;
- count crossings from line-side transitions rather than point presence;
- return `unknown` separately; and
- comply with the provider’s storage and redistribution licence.


## Explicit weekly official-export fallback

A weekly runner may add `--csv-fallback` to the existing PortWatch CLI command.
This does not create a second scheduler. The existing daily GitHub schedule also
passes `--weekly-csv-fallback`: on any day in Malaysia time, the first primary
acquisition failure may reserve one bulk fallback attempt for that ISO calendar
week. Healthy primary feeds never reserve or download the backup. The fallback
stays inside the existing daily job (nominally 08:00 MYT, subject to GitHub
schedule delays), without changing the daily cron. An early-week attempt
consumes the weekly allowance even if the export is stale or unavailable.
After a primary API acquisition failure, it streams the official IMF cached CSV,
validates all records and configured identities, and uses only observations in the
requested date window. Daily observation dates remain distinct from weekly file
publication and retrieval timestamps. Attribution: Sources: UN Global Platform;
IMF PortWatch (https://portwatch.imf.org/). IMF terms apply; this is not a Creative
Commons licence declaration.

Limits are 64 MiB for chokepoints and 1 GiB for the full ports export, with a
120-second acquisition deadline and 300-second validation deadline per feed.
Validated exports are cached under the SQLite directory's `official_exports/`
for seven days, with SHA256 integrity checks. Backfill within a run reuses the
same parsed export. Fresh hosted runners need their existing state/cache restored
if operators want cross-run cache reuse; the code does not assume such restoration.

A complete but old export is an archive, not current data. If the usable feed
advances while another feed is unavailable, Google publication requires bounded,
strictly validated readback of the failed feed's accepted history. The snapshot
is rechecked before report writes; changed or incomplete history holds publication.
Retained observations keep their actual dates, are labelled last-good-only, and
are excluded from current coverage and movers. No missing value becomes zero.
If both acquisition paths fail, or no newer observation date exists while a feed
remains unavailable, the run records a failure rather than a routine no-change.

Validation evidence on 1 November 2026: the official chokepoint export contains
79,940 records through 25 October for all 28 source identities, including all 12
configured straits. The complete ports archive contains 5,703,530 rows through
24 July, older than the tracker's accepted 16 October port observations; it must
not replace those accepted values. These are observation cutoffs, not today's
vessel activity. No licensed vessel-level parked/anchored counts are inferred.

Export acceptance also requires a matching-generation official row count; older
exports without that completeness evidence remain unsuitable for publication.
Announced HTTP lengths are checked. Partial-history publication is verified by
bounded post-write date/value/status readback; an uncertain result is not retried.
The old port archive also fails strict Ningbo–Zhoushan identity resolution.

### Weekly reservation and rollout

The existing `Run_Log` stores a separate `weekly-imf-backup:YYYY-Www`
reservation before the first bulk download, with a unique owning run and
readback verification. Both failed feeds share it. The reservation survives
fresh runners, later run-log updates and interruptions. A failed or uncertain
attempt consumes the week too; it is not automatically retried or erased. This
is deliberately conservative: a transient export outage may leave the backup
unused until the next eligible week. Primary API runs continue daily.

Google-enabled manual `--csv-fallback` runs obey the same weekly reservation
and day eligibility. Local non-Google explicit fallback remains a
local-only diagnostic. Automatic weekly mode requires Google delivery, the
existing main-branch GitHub workflow and its shared concurrency group. The
ledger is not a distributed lock for independent Sheet writers; do not start
another publisher. No credential, permission, paid service or second schedule
is added. Existing byte limits, acquisition/validation deadlines, identity and
count checks, actual observation dates, no-new-data gate, retained-history
fingerprint/readback and the five independent backup locations are unchanged.

Before deploying this version, inspect that week's workflow runs to exclude
an already completed or uncertain equivalent fallback. Legacy successful
`Run_Log` rows do not always identify CSV acquisition, so their silence cannot
prove no backup occurred. If one occurred, defer activation until a new week
or explicitly reconcile that reservation; do not guess. Recheck the main head,
workflow and absence of overlapping runs. The prior chat-based weekly dispatcher
should become read-only monitoring when this code is activated, rather than
remain a second orchestrator. This repository does not change that automation.

A malformed, overflowing or changed ledger, or uncertain reservation write,
blocks acquisition without retrying or rewriting the ledger. Existing code
holds report publication when the required history cannot be verified. A
successful download or a reservation is not evidence of publication: confirm
the exact workflow result and Sheet dates/values after activation. This local
change does not resolve IMF reuse terms, source availability, publication lag
or ambiguous/missing source locations.

