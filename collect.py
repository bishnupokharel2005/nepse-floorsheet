#!/usr/bin/env python3
"""NEPSE floorsheet collector.

Saves one file per market day, in year folders, named after the day the trades
happened (not the day the script ran):

    2026/2026_12_23_floorsheet.csv.gz     (".csv" if config "compress" is false)

Progress is kept in state/status.json. A day is "complete" only when the number
of unique rows equals the total NEPSE reports, so a half-downloaded day is never
saved and is retried on the next run.

    python collect.py --check     # is any work due?  (stdlib only, runs first)
    python collect.py             # do the due work
    python collect.py --verify    # exit 1 if days are unaccounted for or data is stale
    python collect.py --selftest  # is the NEPSE API answering with recent data?
"""
import argparse
import csv
import gzip
import io
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state" / "status.json"
NPT = timezone(timedelta(hours=5, minutes=45))  # Nepal Standard Time

DEFAULTS = {
    "backfill_enabled": True,
    "backfill_start": "2023-07-03",
    "backfill_retest_days": 30,
    "weekend_rule_change_date": "2026-04-12",
    "market_close_hour": 15,
    "holiday_grace_hour": 18,
    "retry_recent_days": 3,
    "stale_data_days": 10,
    "compress": True,
    "max_repo_mb": 4500,
    "run_budget_minutes": 40,
    "max_dates_per_run": 25,
    "page_size": 500,
    "request_pause_seconds": 0.2,
}
PREFERRED_COLUMNS = [
    "businessDate", "stockSymbol", "securityName", "contractId", "tradeTime",
    "buyerMemberId", "sellerMemberId", "contractQuantity", "contractRate",
    "contractAmount", "buyerBrokerName", "sellerBrokerName",
]
# Field names that may carry a row's trade date (the API does not document them).
DATE_KEYS = ("businessDate", "business_date", "tradeDate", "contractDate", "tradeTime")
TERMINAL = ("complete", "holiday")
DIAG = {}  # what this run saw; stored in state/status.json as "last_run"


class DataFormatError(RuntimeError):
    """NEPSE answered, but the rows have a shape this script does not understand."""


# ----------------------------------------------------------------- config/state
def load_config(path=None):
    path = path or CONFIG_PATH
    cfg = dict(DEFAULTS)
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    return cfg


def load_state(path=None):
    path = path or STATE_PATH
    if path.exists():
        st = json.loads(path.read_text(encoding="utf-8"))
        st.setdefault("dates", {})
        st.setdefault("backfill_supported", None)
        return st
    return {"dates": {}, "backfill_supported": None}


def save_state(state, path=None):
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    done = [k for k, v in state["dates"].items() if v.get("status") == "complete"]
    state["data_through"] = max(done) if done else None
    if DIAG:
        state["last_run"] = dict(DIAG)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------------- calendar
def is_candidate_day(d, cfg):
    """Could NEPSE trade on this date? Saturday never. Before the April 2026
    schedule change NEPSE traded Sun-Thu, after it Mon-Fri; days in doubt are
    recorded as holidays when NEPSE publishes nothing for them."""
    wd = d.weekday()  # Mon=0 ... Sun=6
    if wd == 5:
        return False
    if d >= date.fromisoformat(cfg["weekend_rule_change_date"]):
        return wd <= 4
    return True


def expected_latest(now, cfg):
    """The most recent market day whose floorsheet should already be published."""
    d = now.date()
    if now.hour < cfg["market_close_hour"]:
        d -= timedelta(days=1)
    for _ in range(14):
        if is_candidate_day(d, cfg):
            return d
        d -= timedelta(days=1)
    return None


def effective_backfill(state, cfg, today):
    """True / False / None (unknown or due for a re-test)."""
    sup = state.get("backfill_supported")
    if sup is False and cfg["backfill_enabled"]:
        tested = state.get("backfill_tested")
        if not tested or (today - date.fromisoformat(tested)).days >= cfg["backfill_retest_days"]:
            return None
    return sup


def compute_work(state, cfg, now):
    """Returns (forward_due, dated_queue). dated_queue holds dates to fetch by date."""
    today = now.date()
    dates = state["dates"]
    supported = effective_backfill(state, cfg, today)

    exp = expected_latest(now, cfg)
    forward_due = exp is not None and dates.get(exp.isoformat(), {}).get("status") not in TERMINAL

    # A holiday we only inferred (NEPSE published nothing yet) is re-checked for a day.
    for k, v in dates.items():
        if v.get("status") == "holiday" and v.get("provisional") \
                and (today - date.fromisoformat(k)).days <= 1:
            forward_due = True

    incomplete = []
    for k, v in dates.items():
        if v.get("status") != "incomplete":
            continue
        age = (today - date.fromisoformat(k)).days
        if supported is True or age <= cfg["retry_recent_days"]:
            incomplete.append(k)
    if incomplete and supported is not True:
        forward_due = True

    queue = []
    if supported is True:
        queue.extend(date.fromisoformat(k) for k in sorted(incomplete))
    if cfg["backfill_enabled"] and supported is not False:
        cur = date.fromisoformat(cfg["backfill_start"])
        while cur < today:
            if is_candidate_day(cur, cfg) and cur.isoformat() not in dates:
                queue.append(cur)
            cur += timedelta(days=1)
    return forward_due, queue


def repo_data_mb():
    total = 0
    for p in ROOT.iterdir():
        if p.is_dir() and p.name.isdigit():
            total += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return total / 1_000_000


# ---------------------------------------------------------------------- rows
def row_date(r):
    """YYYY-MM-DD of one floorsheet row, whatever the API calls the field."""
    for k in DATE_KEYS:
        v = r.get(k)
        if v:
            s = str(v)[:10]
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                return s
    return ""


def pick_date(rows, source=None):
    counts = Counter(d for d in (row_date(r) for r in rows) if d)
    if counts:
        return counts.most_common(1)[0][0]
    fallback = str(source.market_date() or "")[:10] if source is not None else ""
    if len(fallback) == 10 and fallback[4] == "-" and fallback[7] == "-":
        DIAG["date_from"] = "market status"
        return fallback
    raise DataFormatError(
        "Floorsheet rows have no recognisable date field. Row keys: "
        f"{sorted(rows[0]) if rows else []}")


def dedupe(rows):
    seen, out = set(), []
    for r in rows:
        key = r.get("contractId", r.get("id"))
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(r)
    out.sort(key=lambda r: str(r.get("contractId", "")))
    return out


# ---------------------------------------------------------------------- files
def out_path(d, cfg):
    name = f"{d:%Y_%m_%d}_floorsheet.csv" + (".gz" if cfg["compress"] else "")
    return ROOT / str(d.year) / name


def write_day(d, rows, cfg):
    """Writes the day's file. Returns (path, size_of_the_plain_csv_in_bytes)."""
    path = out_path(d, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = {k for r in rows for k in r}
    cols = [c for c in PREFERRED_COLUMNS if c in keys] + sorted(keys - set(PREFERRED_COLUMNS))
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    data = buf.getvalue().encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    if cfg["compress"]:
        with open(tmp, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            gz.write(data)
    else:
        tmp.write_bytes(data)
    os.replace(tmp, path)
    return path, len(data)


# --------------------------------------------------------------------- source
class NepseSource:
    """Thin wrapper over the community `nepse` package (NepseUnofficialApi).

    NEPSE's server is sometimes flaky (intermittent 404s and read timeouts on
    floorsheet pages), so pages are retried individually and kept in memory:
    a failed page never forces the whole day to be downloaded again."""

    PAGE_TRIES = 6
    PASSES = 4

    def __init__(self, cfg):
        from nepse import Nepse  # imported lazily so --check needs no packages

        self.cfg = cfg
        self.n = Nepse()
        self.n.setTLSVerification(False)  # NEPSE serves an incomplete cert chain
        self._http2 = True
        self._pages = {}

    def _switch_protocol(self):
        """Fall back to HTTP/1.1 (and back) when requests keep failing."""
        import httpx

        self._http2 = not self._http2
        self.n.client = httpx.Client(verify=False, http2=self._http2, timeout=100)
        print(f"  switched to {'HTTP/2' if self._http2 else 'HTTP/1.1'}")

    def _status(self):
        status = self.n.getMarketStatus()
        return status if isinstance(status, dict) else {}

    def market_open(self):
        return str(self._status().get("isOpen", "")).upper() == "OPEN"

    def market_date(self):
        """Date NEPSE's market status refers to (used only if rows carry no date)."""
        try:
            s = str(self._status().get("asOf", ""))[:10]
            return s if len(s) == 10 and s[4] == "-" else None
        except Exception:
            return None

    def _post(self, url):
        for attempt in range(1, self.PAGE_TRIES + 1):
            try:
                return self.n.requestPOSTAPI(
                    url=url, payload_generator=self.n.getPOSTPayloadIDForFloorSheet)
            except Exception as exc:  # network / token / 404 / 403 / timeout
                print(f"  request failed ({exc.__class__.__name__}), try {attempt}/{self.PAGE_TRIES}")
                if attempt == self.PAGE_TRIES:
                    raise
                if attempt == 3:
                    self._switch_protocol()
                time.sleep(min(10 * attempt, 45))

    def _base_url(self, business_date):
        size = self.cfg["page_size"]
        base = f"{self.n.api_end_points['floor_sheet']}?&size={size}&sort=contractId,desc"
        if business_date:
            base += f"&businessDate={business_date.isoformat()}"
        return base

    def first_page(self, business_date=None):
        """(rows, total_elements, total_pages) of page 0."""
        fs = (self._post(self._base_url(business_date)) or {}).get("floorsheets") or {}
        rows = list(fs.get("content") or [])
        return rows, int(fs.get("totalElements", len(rows))), int(fs.get("totalPages", 1 if rows else 0))

    def fetch(self, business_date=None):
        """Whole-market floorsheet. business_date=None means NEPSE's latest day.
        Returns (rows, total_reported_by_nepse). Raises if pages stay missing."""
        key = business_date.isoformat() if business_date else "latest"
        base = self._base_url(business_date)
        cache = self._pages.setdefault(key, {})
        if 0 not in cache:
            fs = (self._post(base) or {}).get("floorsheets") or {}
            content = list(fs.get("content") or [])
            if not content:
                self._pages.pop(key, None)
                return [], 0
            cache[0] = content
            cache["total"] = int(fs.get("totalElements", len(content)))
            cache["pages"] = int(fs.get("totalPages", 1))
        total, pages = cache["total"], cache["pages"]
        for _ in range(self.PASSES):
            missing = [p for p in range(1, pages) if p not in cache]
            if not missing:
                break
            for p in missing:
                time.sleep(self.cfg["request_pause_seconds"])
                try:
                    nxt = self._post(f"{base}&page={p}") or {}
                    cache[p] = list((nxt.get("floorsheets") or {}).get("content") or [])
                except Exception:
                    pass  # leave it missing; the next pass retries just this page
            if any(p not in cache for p in range(1, pages)):
                time.sleep(30)
        missing = [p for p in range(1, pages) if p not in cache]
        if missing:
            raise RuntimeError(f"{len(missing)} of {pages} pages could not be downloaded "
                               f"(kept for the next try)")
        rows = [r for p in range(pages) for r in cache[p]]
        self._pages.pop(key, None)
        return rows, total


# ----------------------------------------------------------------- processing
def record_day(state, cfg, d, rows, total):
    """Save one day if complete. Returns the status string."""
    rows = dedupe(rows)
    key = d.isoformat()
    if len(rows) >= total:
        path, nbytes = write_day(d, rows, cfg)
        state["dates"][key] = {"status": "complete", "rows": len(rows), "expected": total,
                               "csv_bytes": nbytes,
                               "file": str(path.relative_to(ROOT)).replace("\\", "/")}
        print(f"  {key}: complete, {len(rows)} rows -> {path.relative_to(ROOT)}")
        return "complete"
    state["dates"][key] = {"status": "incomplete", "rows": len(rows), "expected": total}
    print(f"  {key}: incomplete ({len(rows)}/{total}), will retry")
    return "incomplete"


def mark_holidays(state, cfg, latest, now):
    """NEPSE's 'latest floorsheet' is its newest trading day, so any market day
    after it that has already ended had no trading."""
    today = now.date()
    d = max(latest + timedelta(days=1), today - timedelta(days=30))
    while d <= today:
        ended = d < today or now.hour >= cfg["holiday_grace_hour"]
        key = d.isoformat()
        if ended and is_candidate_day(d, cfg) and state["dates"].get(key, {}).get("status") not in TERMINAL:
            state["dates"][key] = {"status": "holiday", "provisional": True,
                                   "note": "NEPSE published no floorsheet for this day"}
            print(f"  {key}: no floorsheet published, recorded as holiday")
        d += timedelta(days=1)


def run_forward(state, cfg, source, now):
    """Fetch NEPSE's latest floorsheet and file it under the date of its trades."""
    if source.market_open():
        print("Market is still open; floorsheet not final. Will retry.")
        DIAG["forward"] = "market open, skipped"
        return
    rows0, total0, pages0 = source.first_page(None)
    DIAG["forward"] = {"rows_on_first_page": len(rows0), "total": total0, "pages": pages0}
    if not rows0:
        print("NEPSE returned no floorsheet rows.")
        return
    DIAG["forward"]["row_keys"] = sorted(rows0[0])
    latest = date.fromisoformat(pick_date(rows0, source))
    DIAG["forward"]["latest_date"] = latest.isoformat()
    print(f"  NEPSE's latest floorsheet is for {latest} ({total0} trades)")

    have = state["dates"].get(latest.isoformat(), {})
    if have.get("status") == "complete" and have.get("rows", 0) >= total0:
        print(f"  {latest}: already saved, nothing to download")
    else:
        rows, total = source.fetch(None)
        by_date = {}
        for r in rows:
            by_date.setdefault(row_date(r) or latest.isoformat(), []).append(r)
        for k, items in sorted(by_date.items()):
            expected = total if len(by_date) == 1 else len(dedupe(items))
            record_day(state, cfg, date.fromisoformat(k), items, expected)
        latest = max(date.fromisoformat(k) for k in by_date)
    mark_holidays(state, cfg, latest, now)


def run_dated(state, cfg, source, d):
    """Fetch one past date. Returns 'ok', 'holiday', 'incomplete' or 'mismatch'."""
    rows, total = source.fetch(d)
    key = d.isoformat()
    if not rows:
        state["dates"][key] = {"status": "holiday", "note": "NEPSE returned no trades"}
        print(f"  {key}: no trades (holiday)")
        return "holiday"
    row_dates = {row_date(r) for r in rows}
    if row_dates != {key}:
        print(f"  {key}: NEPSE returned {sorted(row_dates)[:3]} instead (date ignored)")
        return "mismatch"
    return "ok" if record_day(state, cfg, d, rows, total) == "complete" else "incomplete"


def probe_backfill(state, cfg, source, queue, today):
    """Decide whether NEPSE honours a past date on the all-market floorsheet.
    Two *different* dates must each come back with their own trades: if NEPSE
    ignores the date it returns its latest day, which could coincide with one."""
    diag = {"tried": []}
    DIAG["probe"] = diag
    matches = []
    for d in list(reversed(queue))[:8]:
        rows, total, _pages = source.first_page(d)
        if not rows:
            diag["tried"].append({"asked": d.isoformat(), "rows": 0})
            continue  # may just be a holiday; not proof either way
        got = sorted({row_date(r) or "?" for r in rows})[:3]
        diag["tried"].append({"asked": d.isoformat(), "got": got, "total": total})
        if got != [d.isoformat()]:
            state["backfill_supported"] = False
            state["backfill_tested"] = today.isoformat()
            print(f"Backfill test: asked for {d}, NEPSE returned {got}. Past dates are not served.")
            return
        matches.append(d)
        if len(matches) == 2:
            state["backfill_supported"] = True
            state["backfill_tested"] = today.isoformat()
            print("Backfill test: NEPSE serves past dates. Backfill ON.")
            return
    print("Backfill test inconclusive; will test again next run.")


def run(cfg, state, source, now, clock=time.monotonic):
    DIAG.clear()
    DIAG["started_npt"] = now.strftime("%Y-%m-%d %H:%M")
    deadline = clock() + cfg["run_budget_minutes"] * 60
    today = now.date()
    state.setdefault("tracking_since", today.isoformat())
    forward_due, queue = compute_work(state, cfg, now)

    if forward_due:
        print("Fetching NEPSE's latest floorsheet...")
        run_forward(state, cfg, source, now)
        save_state(state)
        forward_due, queue = compute_work(state, cfg, now)

    if queue and effective_backfill(state, cfg, today) is None:
        print("Testing whether NEPSE serves past dates...")
        probe_backfill(state, cfg, source, queue, today)
        save_state(state)
        forward_due, queue = compute_work(state, cfg, now)

    if state.get("backfill_supported") is True:
        done = 0
        for d in queue:
            if clock() > deadline or done >= cfg["max_dates_per_run"]:
                break
            if repo_data_mb() > cfg["max_repo_mb"]:
                print(f"Stopping: data folders exceed {cfg['max_repo_mb']} MB. "
                      f"Raise max_repo_mb in config.json.")
                break
            print(f"Fetching {d}...")
            try:
                result = run_dated(state, cfg, source, d)
            except Exception as exc:
                print(f"  {d}: failed ({exc.__class__.__name__}: {exc}); will retry next run")
                continue
            if result == "mismatch":
                state["backfill_supported"] = False
                state["backfill_tested"] = today.isoformat()
                break
            done += 1
            save_state(state)
    save_state(state)


# ------------------------------------------------------------------------ CLI
def cmd_check(cfg, state, now):
    forward_due, queue = compute_work(state, cfg, now)
    mb = repo_data_mb()
    paused = mb > cfg["max_repo_mb"]
    needed = (forward_due or bool(queue)) and not paused
    if paused:
        print(f"::error::Data is {mb:.0f} MB, over max_repo_mb={cfg['max_repo_mb']}. "
              f"Raise the limit in config.json.")
    print(f"forward_due={forward_due} queued_dates={len(queue)} "
          f"backfill_supported={state.get('backfill_supported')} -> work_needed={needed}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"work_needed={'true' if needed else 'false'}\n")
    return 0


def cmd_verify(cfg, state, now):
    """Exit 1 if a market day is neither saved nor recorded as a holiday, or the data is stale."""
    today = now.date()
    since = date.fromisoformat(state.get("tracking_since") or today.isoformat())
    problems = []
    d = since
    while d <= today - timedelta(days=2):
        if is_candidate_day(d, cfg) and state["dates"].get(d.isoformat(), {}).get("status") not in TERMINAL:
            problems.append(f"{d} was neither collected nor recorded as a holiday")
        d += timedelta(days=1)
    for k, v in sorted(state["dates"].items()):
        if v.get("status") == "incomplete" and (today - date.fromisoformat(k)).days >= 2:
            problems.append(f"{k} is still incomplete ({v.get('rows')}/{v.get('expected')} rows)")
    through = state.get("data_through")
    if through:
        age = (today - date.fromisoformat(through)).days
        if age > cfg["stale_data_days"]:
            problems.append(f"newest saved day is {through}, {age} days ago")
    elif (today - since).days > 5:
        problems.append(f"no floorsheet has been saved since tracking began on {since}")
    complete = sum(1 for v in state["dates"].values() if v.get("status") == "complete")
    holidays = sum(1 for v in state["dates"].values() if v.get("status") == "holiday")
    print(f"Tracking since {since}; {complete} day(s) saved, {holidays} holiday(s); "
          f"newest saved day: {through}")
    for p in problems:
        print(f"::error::{p}")
    print("VERIFY: OK" if not problems else f"VERIFY: {len(problems)} problem(s)")
    return 1 if problems else 0


def cmd_selftest(cfg, now):
    """Is the NEPSE API answering with recent data? Exit 1 if not."""
    print(f"NEPSE API self-test, {now:%Y-%m-%d %H:%M} Nepal time")
    src = NepseSource(cfg)
    try:
        print(f"Market status : {src._status()}")
    except Exception as exc:
        print(f"Market status : FAILED ({exc.__class__.__name__}: {exc})")
    try:
        rows, total, pages = src.first_page(None)
    except Exception as exc:
        print(f"::error::Latest floorsheet request FAILED ({exc.__class__.__name__}: {exc})")
        return 1
    if not rows:
        print("::error::Latest floorsheet returned no rows")
        return 1
    print(f"Row fields    : {sorted(rows[0])}")
    print(f"Sample row    : {json.dumps(rows[0], ensure_ascii=False)[:300]}")
    try:
        latest = pick_date(rows, src)
    except DataFormatError as exc:
        print(f"::error::{exc}")
        return 1
    age = (now.date() - date.fromisoformat(latest)).days
    print(f"Latest floorsheet: {latest} ({age} day(s) ago), {total} trades, "
          f"{pages} pages of {cfg['page_size']}")
    missing = {"contractId", "stockSymbol"} - set(rows[0])
    if missing:
        print(f"::error::Expected fields missing from rows: {sorted(missing)}")
        return 1
    ok = age <= 7
    if not ok:
        print(f"::error::Latest data is {age} days old (more than 7)")
    try:  # does NEPSE serve a past date on the all-market call?
        d = date.fromisoformat(latest) - timedelta(days=1)
        for _ in range(7):
            if is_candidate_day(d, cfg):
                prow, ptotal, _pp = src.first_page(d)
                if prow:
                    got = sorted({row_date(r) or "?" for r in prow})
                    verdict = ("serves past dates" if got == [d.isoformat()]
                               else f"IGNORES the date (returned {got})")
                    print(f"Past-date test : {d} -> {verdict} ({ptotal} trades)")
                    break
            d -= timedelta(days=1)
        else:
            print("Past-date test : no data found for the 7 days before the latest day")
    except Exception as exc:
        print(f"Past-date test : FAILED ({exc.__class__.__name__}: {exc})")
    print("RESULT: API is working" if ok else "RESULT: API reachable but data is stale")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    cfg, state = load_config(), load_state()
    now = datetime.now(NPT)
    if args.check:
        return cmd_check(cfg, state, now)
    if args.verify:
        return cmd_verify(cfg, state, now)
    if args.selftest:
        return cmd_selftest(cfg, now)
    try:
        run(cfg, state, NepseSource(cfg), now)
    except DataFormatError as exc:  # needs a code change: make the run red
        DIAG["error"] = str(exc)
        save_state(state)
        print(f"::error::{exc}")
        return 1
    except Exception as exc:  # NEPSE down etc.: keep progress, retry in 15 minutes
        DIAG["error"] = f"{exc.__class__.__name__}: {exc}"
        save_state(state)
        print(f"::warning::Run stopped early ({exc.__class__.__name__}: {exc}). "
              f"Progress is saved; the next scheduled run continues.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
