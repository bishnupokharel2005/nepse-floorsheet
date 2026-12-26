# nepse-floorsheet

Collects the NEPSE floorsheet for every market day with GitHub Actions and stores one
file per day in year folders:

```
2026/
  2026_12_23_floorsheet.csv
  2026_12_24_floorsheet.csv
state/status.json        <- which days are complete / holiday / still to do
config.json              <- settings
collect.py               <- the collector
upload.ps1               <- PowerShell uploader
```

The file name is the **day the trades happened**, not the day the job ran.

## How it works

- GitHub runs the workflow **every 15 minutes**. A quick check decides if anything is due; if not,
  the job ends in seconds.
- **Daily:** from 3:00 PM Nepal time on a market day, it downloads the day's floorsheet. A day is saved
  only when the row count equals the total NEPSE reports, so a half-finished day is never saved. If it
  is incomplete (or the market is still open, or NEPSE is down) it simply tries again 15 minutes later.
- **Catch-up:** any earlier day that is missing or incomplete is fetched automatically, including over
  the weekend.
- **Holidays:** Saturday is never collected, and from April 2026 Sunday is not either (NEPSE trades
  Monday to Friday). A weekday with no data from NEPSE is recorded as a holiday in `state/status.json`
  and not retried. Before the April 2026 schedule change NEPSE traded Sunday to Thursday; those days
  are probed once and recorded the same way.
- **Backfill:** on the first run the collector tests whether NEPSE serves past dates. If two different
  past dates come back correctly, it fills in every day from `backfill_start` (default 2023-07-03) in
  batches of up to 40 minutes, oldest first, until done. If NEPSE ignores the date, backfill switches
  itself off and the repo collects daily only. See `backfill_supported` in `state/status.json`.

## Step-by-step setup (Windows)

1. Install Git if needed: open PowerShell and run `winget install --id Git.Git -e`, then open a new window.
2. Unzip `nepse-floorsheet.zip` into a normal folder such as `C:\Users\BISHNU\Documents`
   (not `C:\Windows\System32`).
3. Open the folder `nepse-floorsheet`, click the address bar, type `powershell` and press Enter.
4. Run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\upload.ps1
   ```
5. If asked, enter your GitHub email. A browser window opens for GitHub sign-in.
6. Without the GitHub CLI the script opens https://github.com/new. Keep the name `nepse-floorsheet`,
   choose **Public**, add nothing else, click **Create repository**, then press Enter in PowerShell.
7. The script pushes the files and opens the **Actions** tab. The first run starts within a minute.
8. Open the run to watch it. A run that says "work_needed=false" and ends in seconds is normal.
9. Check results under the year folder (for example `2026`) and in `state/status.json`.

To run it by hand later: **Actions -> NEPSE floorsheet -> Run workflow**.

## Is the NEPSE API working? (health check)

- **Actions -> NEPSE API health check -> Run workflow** tests the API in about a minute. The log shows the
  market status, the latest trading day found, its number of trades and pages, a sample row, and whether
  NEPSE serves past dates. A green run ends with `RESULT: API is working`. It fails if the latest data is
  more than 7 days old. The same check runs automatically at 5 PM Nepal time Monday-Friday, so a red run
  (and GitHub's email) tells you quickly.
- Locally: `python collect.py --selftest`.
- `state/status.json` shows `data_through` (the newest complete day) and `updated_utc`.

**Known NEPSE problems (checked 26 Dec 2026):** the library's issue #69 (opened 26 Dec) reports floorsheet
pages intermittently returning HTTP 404 or timing out, and issue #58 reports 403 errors on the per-company
endpoint. The library has had no new release since 7 June 2026. The collector copes by retrying each page
up to 6 times (with growing waits), switching between HTTP/2 and HTTP/1.1 when requests keep failing,
re-downloading only the failed pages (never the whole day), never saving a partial day, and trying again
every 15 minutes.

## Settings (`config.json`)

| Key | Meaning |
|---|---|
| `backfill_enabled` / `backfill_start` | Fill in past days, starting from this date |
| `compress` | `true` saves `.csv.gz` (about 5x smaller) |
| `max_repo_mb` | Stops downloading when the year folders pass this size |
| `market_close_hour` | Hour (Nepal time) after which the day's floorsheet is collected |
| `weekend_rule_change_date` | Date NEPSE moved to Monday-Friday trading |
| `run_budget_minutes`, `max_dates_per_run` | Size of each backfill batch |

## Important: repository size

A full day is roughly 40,000+ rows, about 5-6 MB as `.csv`. That is about 1.5 GB per year, so a backfill
from 2023 would be roughly 5 GB as plain CSV. GitHub recommends repositories stay under about 1 GB.
`max_repo_mb` (default 4000) stops the collector before it goes too far. Before the first run you can set
`"compress": true` in `config.json`, which cuts this to about 300 MB per year.

## Notes

- Data comes from NEPSE through the unofficial community package
  [NepseUnofficialApi](https://github.com/basic-bgnr/NepseUnofficialApi). If NEPSE changes its site the
  runs show a warning and resume once the package is updated.
- Public repositories get free Actions minutes. In a private repository the 15-minute checks use your
  monthly quota.
- GitHub pauses scheduled workflows in a repository with no activity for 60 days. Data commits count as
  activity; if the market is closed for a long time, press **Run workflow** once.
- Tests (no network): `python -m unittest discover -s tests -v`
