#!/usr/bin/env python3
"""NEPSE floorsheet collector.

Saves one file per market day, in year folders, named after the day the trades
happened (not the day the script ran):

    2026/2026_12_23_floorsheet.csv        (".csv.gz" if config "compress" is true)

Progress is kept in state/status.json. A day is "complete" only when the number
of unique rows equals the total NEPSE reports, so a half-downloaded day is never
saved and is retried on the next run.

    python collect.py --check     # prints whether any work is due (stdlib only)
    python collect.py             # does the due work
    python collect.py --selftest  # is the NEPSE API answering with recent data?
"""
import argparse
import csv
import gzip
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state" / "status.json"
NPT = timezone(timedelta(hours=5, minutes=45))  # Nepal Standard Time

DEFAULTS = {
    "backfill_enabled": True,
    "backfill_start": "2023-07-03",
    "weekend_rule_change_date": "2026-04-12",
    "market_close_hour": 15,
    "holiday_grace_hour": 18,
    "retry_recent_days": 3,
    "compress": False,
    "max_repo_mb": 4000,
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
TERMINAL = ("complete", "holiday")


# ----------------------------------------------------------------- config/state
def load_config(path=CONFIG_PATH):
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
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------------- calendar
def is_candidate_day(d, cfg):
    """Could NEPSE trade on this date? Saturday never. Before the April 2026
    schedule change NEPSE traded Sun-Thu, after it Mon-Fri; days in doubt are
    probed once and recorded as holidays if NEPSE has no data for them."""
    wd = d.weekday()  # Mon=0 ... Sun=6
    if wd == 5:
        return False
    if d >= date.fromisoformat(cfg["weekend_rule_change_date"]):
        return wd <= 4
    return True


def compute_work(state, cfg, now):
    """Returns (forward_due, dated_queue). dated_queue holds dates to fetch by date."""
    today = now.date()
    dates = state["dates"]
    supported = state.get("backfill_supported")

    forward_due = (
        is_candidate_day(today, cfg)
        and now.hour >= cfg["market_close_hour"]
        and dates.get(today.isoformat(), {}).get("status") not in TERMINAL
    )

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


# ---------------------------------------------------------------------- files
def out_path(d, cfg):
    name = f"{d:%Y_%m_%d}_floorsheet.csv" + (".gz" if cfg["compress"] else "")
    return ROOT / str(d.year) / name


def write_day(d, rows, cfg):
    path = out_path(d, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = {k for r in rows for k in r}
    cols = [c for c in PREFERRED_COLUMNS if c in keys] + sorted(keys - set(PREFERRED_COLUMNS))
    tmp = path.with_name(path.name + ".tmp")
    opener = gzip.open if cfg["compress"] else open
    with opener(tmp, "wt", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)
    return path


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

    def market_open(self):
        status = self.n.getMarketStatus()
        return isinstance(status, dict) and str(status.get("isOpen", "")).upper() == "OPEN"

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
        """(rows, total_elements, total_pages) of page 0. Used by the self-test."""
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
        path = write_day(d, rows, cfg)
        state["dates"][key] = {"status": "complete", "rows": len(rows),
                               "file": str(path.relative_to(ROOT)).replace("\\", "/")}
        print(f"  {key}: complete, {len(rows)} rows -> {path.relative_to(ROOT)}")
        return "complete"
    state["dates"][key] = {"status": "incomplete", "rows": len(rows), "expected": total}
    print(f"  {key}: incomplete ({len(rows)}/{total}), will retry")
    return "incomplete"


def run_forward(state, cfg, source, now):
    """Fetch NEPSE's latest floorsheet and file it under the date of its trades."""
    if source.market_open():
        print("Market is still open; floorsheet not final. Will retry.")
        return
    rows, total = source.fetch(None)
    today = now.date()
    if rows:
        by_date = {}
        for r in rows:
            by_date.setdefault(str(r.get("businessDate", ""))[:10], []).append(r)
        by_date.pop("", None)
        for k, items in sorted(by_date.items()):
            if len(by_date) == 1:
                record_day(state, cfg, date.fromisoformat(k), items, total)
            else:  # unexpected mix of days: trust each day's own row count only
                record_day(state, cfg, date.fromisoformat(k), items, len(dedupe(items)))
    latest = max((k for k in state["dates"] if state["dates"][k]["status"] == "complete"),
                 default=None)
    key = today.isoformat()
    if (is_candidate_day(today, cfg) and now.hour >= cfg["holiday_grace_hour"]
            and state["dates"].get(key, {}).get("status") not in TERMINAL
            and (latest is None or latest < key)):
        state["dates"][key] = {"status": "holiday", "provisional": True,
                               "note": "no floorsheet published for this day"}
        print(f"  {key}: no data after {cfg['holiday_grace_hour']}:00 NPT, recorded as holiday")


def run_dated(state, cfg, source, d):
    """Fetch one past date. Returns 'ok', 'holiday', 'incomplete' or 'mismatch'."""
    rows, total = source.fetch(d)
    key = d.isoformat()
    if not rows:
        state["dates"][key] = {"status": "holiday", "note": "NEPSE returned no trades"}
        print(f"  {key}: no trades (holiday)")
        return "holiday"
    row_dates = {str(r.get("businessDate", ""))[:10] for r in rows}
    if row_dates != {key}:
        print(f"  {key}: NEPSE returned {sorted(row_dates)[:3]} instead (date ignored)")
        return "mismatch"
    return "ok" if record_day(state, cfg, d, rows, total) == "complete" else "incomplete"


def probe_backfill(state, cfg, source, queue):
    """Decide once whether NEPSE honours a past date on the all-market floorsheet."""
    # Two *different* dates must each come back with their own trades. One match
    # alone proves nothing: if NEPSE ignores the date it returns its latest day,
    # which could coincide with the date we asked for.
    matches = []
    for d in list(reversed(queue))[:8]:
        rows, total = source.fetch(d)
        if not rows:
            continue  # may just be a holiday; not proof either way
        row_dates = {str(r.get("businessDate", ""))[:10] for r in rows}
        if row_dates != {d.isoformat()}:
            state["backfill_supported"] = False
            print("Backfill test: NEPSE ignores the date. Backfill OFF (daily only).")
            return
        matches.append((d, rows, total))
        if len(matches) == 2:
            state["backfill_supported"] = True
            for md, mrows, mtotal in matches:
                record_day(state, cfg, md, mrows, mtotal)
            print("Backfill test: NEPSE serves past dates. Backfill ON.")
            return
    print("Backfill test inconclusive; will test again next run.")


def run(cfg, state, source, now, clock=time.monotonic):
    deadline = clock() + cfg["run_budget_minutes"] * 60
    forward_due, queue = compute_work(state, cfg, now)

    if forward_due:
        print("Fetching NEPSE's latest floorsheet...")
        run_forward(state, cfg, source, now)
        save_state(state)
        forward_due, queue = compute_work(state, cfg, now)

    if queue and state.get("backfill_supported") is None:
        print("Testing whether NEPSE serves past dates...")
        probe_backfill(state, cfg, source, queue)
        save_state(state)
        forward_due, queue = compute_work(state, cfg, now)

    if state.get("backfill_supported") is True:
        done = 0
        for d in queue:
            if clock() > deadline or done >= cfg["max_dates_per_run"]:
                break
            if repo_data_mb() > cfg["max_repo_mb"]:
                print(f"Stopping: data folders exceed {cfg['max_repo_mb']} MB. "
                      f"Set \"compress\": true in config.json or raise max_repo_mb.")
                break
            print(f"Fetching {d}...")
            try:
                result = run_dated(state, cfg, source, d)
            except Exception as exc:
                print(f"  {d}: failed ({exc.__class__.__name__}: {exc}); will retry next run")
                continue
            if result == "mismatch":
                state["backfill_supported"] = False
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
              f"Set compress=true or raise the limit in config.json.")
    print(f"forward_due={forward_due} queued_dates={len(queue)} "
          f"backfill_supported={state.get('backfill_supported')} -> work_needed={needed}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"work_needed={'true' if needed else 'false'}\n")
    return 0


def cmd_selftest(cfg, now):
    """Is the NEPSE API answering with recent data? Exit 1 if not."""
    print(f"NEPSE API self-test, {now:%Y-%m-%d %H:%M} Nepal time")
    src = NepseSource(cfg)
    try:
        print(f"Market status : {src.n.getMarketStatus()}")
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
    latest = max(str(r.get("businessDate", ""))[:10] for r in rows)
    age = (now.date() - date.fromisoformat(latest)).days
    print(f"Latest floorsheet: businessDate={latest} ({age} day(s) ago), "
          f"{total} trades, {pages} pages of {cfg['page_size']}")
    print(f"Sample row     : {json.dumps(rows[0], ensure_ascii=False)[:300]}")
    missing = {"businessDate", "contractId", "stockSymbol"} - set(rows[0])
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
                    got = {str(r.get("businessDate", ""))[:10] for r in prow}
                    verdict = "serves past dates" if got == {d.isoformat()} else f"IGNORES the date (returned {sorted(got)})"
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
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    cfg, state = load_config(), load_state()
    now = datetime.now(NPT)
    if args.check:
        return cmd_check(cfg, state, now)
    if args.selftest:
        return cmd_selftest(cfg, now)
    try:
        run(cfg, state, NepseSource(cfg), now)
    except Exception as exc:  # NEPSE down etc.: keep progress, retry in 15 minutes
        save_state(state)
        print(f"::warning::Run stopped early ({exc.__class__.__name__}: {exc}). "
              f"Progress is saved; the next scheduled run continues.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
