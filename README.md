# nepse-floorsheet

Collects the NEPSE floorsheet for every market day with GitHub Actions and keeps one file per day
in year folders. It is built to run unattended for years.

```
2026/
  2026_12_23_floorsheet.csv.gz     <- one file per market day, named after the TRADE date
state/status.json                  <- every day: complete / holiday / incomplete, plus what the last run saw
config.json                        <- settings
collect.py                         <- the collector
upload.ps1                         <- PowerShell uploader
```

Files are stored compressed (`.csv.gz`, about 5x smaller) so the repo stays far below GitHub's size
limits for many years. The **local sync** unpacks them, so your MEGA folder gets plain
`2026_12_23_floorsheet.csv` files.

## How it works

- GitHub runs the workflow **every 15 minutes**. A quick check decides if anything is due; if not, the
  job ends in seconds.
- **Every market day** (and on weekends and holidays too) it asks one question: *has the most recent
  market day been saved or recorded as a holiday?* If not, it downloads NEPSE's latest floorsheet and files
  it under the date of its trades. It starts at 3 PM Nepal time and keeps trying every 15 minutes until done.
- A day is saved only when the number of rows equals the total NEPSE reports. A half-finished day is never
  saved; if NEPSE is down, returns errors, or the market is still open, it tries again 15 minutes later.
- **Holidays** are detected from NEPSE itself: NEPSE's "latest floorsheet" is its newest trading day, so a
  market day after it that has already ended had no trading and is recorded as a holiday. Saturday is never
  a market day, and since April 2026 neither is Sunday. If a day was marked a holiday too early and NEPSE
  publishes it later, the day is re-checked for a day and the real data replaces the holiday mark.
- **Past dates:** the all-market floorsheet endpoint normally returns only NEPSE's newest day. The collector
  tests this (and re-tests it every 30 days). If NEPSE ever starts serving past dates, it automatically
  backfills from `backfill_start` in `config.json`.

## What keeps it running for years

| Risk | Protection |
|---|---|
| NEPSE page errors / timeouts | Per-page retries with growing waits, HTTP/2 <-> HTTP/1.1 fallback, only failed pages are re-downloaded |
| A run fails or GitHub skips a schedule | Runs every 15 minutes; progress is saved after every day |
| GitHub switches off schedules after 60 quiet days | `Keep alive` workflow writes a heartbeat commit monthly and re-enables the workflows |
| A day is silently missed | `Health check` runs daily and turns red (GitHub emails you) if a market day is neither saved nor a holiday, or the newest data is over 10 days old |
| NEPSE changes its data format | The run turns red with a clear message instead of silently saving nothing; `state/status.json` -> `last_run` shows what NEPSE returned |
| Repo growth | Compressed files: roughly 300 MB per year. The collector pauses at `max_repo_mb` (4500) |

## See what happened

- `state/status.json`: `data_through` (newest saved day), `tracking_since`, every day's status, and
  `last_run` (rows seen, field names, the backfill test result, any error).
- **Actions -> Health check -> Run workflow** tests the API in about a minute and prints the market
  status, the latest day found, a sample row and its field names.
- Locally: `python collect.py --selftest`, `python collect.py --verify`.

## Step-by-step setup (Windows)

1. Install Git if needed: `winget install --id Git.Git -e`, then open a new PowerShell window.
2. Unzip into a normal folder that Windows Security does not guard, for example `C:\Projects`
   (Documents and Desktop are protected and can block Git).
3. Open PowerShell in `C:\Projects\nepse-floorsheet` and run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\upload.ps1
   ```
4. Sign in as `bishnupokharel2005` when the browser opens. Create the repo as **Public** if asked.
5. Open the **Actions** tab. The first run starts within a minute.

To update later: copy the new files over the folder and run `upload.ps1` again.

## Settings (`config.json`)

| Key | Meaning |
|---|---|
| `compress` | `true` saves `.csv.gz`; `false` saves plain `.csv` (about 1.5 GB per year) |
| `backfill_enabled` / `backfill_start` / `backfill_retest_days` | Past-date backfill, used only if NEPSE serves past dates |
| `market_close_hour` / `holiday_grace_hour` | Hour (Nepal time) the floorsheet is collected / a missing day is called a holiday |
| `weekend_rule_change_date` | Date NEPSE moved to Monday-Friday trading |
| `stale_data_days` | Health check turns red if the newest saved day is older than this |
| `max_repo_mb` | Stops downloading when the year folders pass this size |

## Notes

- Data comes from NEPSE through the unofficial community package
  [NepseUnofficialApi](https://github.com/basic-bgnr/NepseUnofficialApi), whose last release was June 2026.
  If NEPSE changes its site, the health check turns red; update the package or ask for a fix.
- Public repositories get free Actions minutes. In a private repository the 15-minute checks use your quota.
- Tests (no network): `python -m unittest discover -s tests -v`
