"""Offline tests with a fake NEPSE source (no network needed).

    python -m unittest discover -s tests -v
"""
import gzip
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collect  # noqa: E402

NPT = collect.NPT


def make_rows(day, n, start=1, key="businessDate"):
    return [{key: day if key != "tradeTime" else f"{day}T14:59:59.1", "stockSymbol": "UPCL",
             "contractId": f"{day.replace('-', '')}{i:06d}", "contractQuantity": 10,
             "contractRate": 345, "contractAmount": 3450} for i in range(start, start + n)]


class FakeSource:
    def __init__(self, latest=None, by_date=None, honours_date=True, open_=False, asof=None):
        self.latest, self.by_date = latest, by_date or {}
        self.honours_date, self.open_, self.asof = honours_date, open_, asof
        self.fetch_calls, self.page_calls = [], []

    def market_open(self):
        return self.open_

    def market_date(self):
        return self.asof

    def _get(self, d):
        if d is None or not self.honours_date:
            rows, total = self.latest if self.latest else ([], 0)
        else:
            rows, total = self.by_date.get(d.isoformat(), ([], 0))
        return list(rows), total

    def first_page(self, d=None):
        self.page_calls.append(d)
        rows, total = self._get(d)
        return rows, total, 1 if rows else 0

    def fetch(self, d=None):
        self.fetch_calls.append(d)
        return self._get(d)


class Base(unittest.TestCase):
    def setUp(self):
        collect.DIAG.clear()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._orig = (collect.ROOT, collect.STATE_PATH)
        collect.ROOT, collect.STATE_PATH = root, root / "state" / "status.json"
        self.cfg = dict(collect.DEFAULTS, backfill_start="2026-12-14",
                        request_pause_seconds=0, compress=False)

    def tearDown(self):
        collect.ROOT, collect.STATE_PATH = self._orig
        self.tmp.cleanup()

    def now(self, y, m, d, h=15, mi=20):
        return datetime(y, m, d, h, mi, tzinfo=NPT)


class CalendarTests(Base):
    def test_saturday_never_and_weekends_after_change(self):
        self.assertFalse(collect.is_candidate_day(date(2026, 12, 26), self.cfg))  # Sat
        self.assertFalse(collect.is_candidate_day(date(2026, 12, 27), self.cfg))  # Sun
        self.assertTrue(collect.is_candidate_day(date(2026, 12, 25), self.cfg))   # Fri
        self.assertTrue(collect.is_candidate_day(date(2025, 1, 5), self.cfg))     # old Sunday

    def test_expected_latest(self):
        self.assertEqual(collect.expected_latest(self.now(2026, 12, 27, 10, 0), self.cfg), date(2026, 12, 25))
        self.assertEqual(collect.expected_latest(self.now(2026, 12, 28, 11, 0), self.cfg), date(2026, 12, 25))
        self.assertEqual(collect.expected_latest(self.now(2026, 12, 28, 15, 10), self.cfg), date(2026, 12, 28))


class ForwardTests(Base):
    def test_weekend_start_collects_latest_trading_day(self):
        """The reported bug: repo goes live on a weekend and must still collect the last market day."""
        cfg = dict(self.cfg, backfill_enabled=False)
        state = collect.load_state()
        now = self.now(2026, 12, 26, 23, 0)  # Saturday night
        fwd, _ = collect.compute_work(state, cfg, now)
        self.assertTrue(fwd)
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        collect.run(cfg, state, src, now)
        self.assertTrue((collect.ROOT / "2026" / "2026_12_24_floorsheet.csv").exists())
        self.assertEqual(state["dates"]["2026-12-25"]["status"], "holiday")  # Fri: nothing published
        fwd, _ = collect.compute_work(state, cfg, self.now(2026, 12, 27, 10, 0))
        self.assertFalse(fwd)  # nothing more to do until Monday 3 PM

    def test_monday_after_close_collects_new_day_once(self):
        cfg = dict(self.cfg, backfill_enabled=False)
        state = collect.load_state()
        src = FakeSource(latest=(make_rows("2026-12-28", 4), 4))
        collect.run(cfg, state, src, self.now(2026, 12, 28, 15, 20))
        self.assertEqual(state["dates"]["2026-12-28"]["status"], "complete")
        self.assertEqual(len(src.fetch_calls), 1)
        fwd, _ = collect.compute_work(state, cfg, self.now(2026, 12, 28, 15, 35))
        self.assertFalse(fwd)

    def test_already_saved_day_is_not_downloaded_again(self):
        state = collect.load_state()
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 24, 15, 30))
        self.assertEqual(len(src.fetch_calls), 1)
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 24, 15, 45))
        self.assertEqual(len(src.fetch_calls), 1)

    def test_file_named_after_trade_date_not_run_date(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 9, 0))
        f = collect.ROOT / "2026" / "2026_12_24_floorsheet.csv"
        self.assertTrue(f.exists())
        self.assertEqual(len(f.read_text().strip().splitlines()), 6)  # header + 5

    def test_incomplete_day_not_saved_and_retried(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 9))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 24, 15, 30))
        self.assertEqual(state["dates"]["2026-12-24"]["status"], "incomplete")
        self.assertFalse((collect.ROOT / "2026").exists())
        fwd, _ = collect.compute_work(state, self.cfg, self.now(2026, 12, 24, 15, 45))
        self.assertTrue(fwd)

    def test_skips_while_market_open(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5), open_=True)
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 24, 15, 0))
        self.assertEqual((src.page_calls, src.fetch_calls), ([], []))

    def test_holiday_only_recorded_after_grace_hour(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 16, 0))
        self.assertNotIn("2026-12-25", state["dates"])
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 18, 30))
        self.assertEqual(state["dates"]["2026-12-25"]["status"], "holiday")

    def test_late_published_day_replaces_provisional_holiday(self):
        state = collect.load_state()
        state["dates"]["2026-12-25"] = {"status": "holiday", "provisional": True}
        fwd, _ = collect.compute_work(state, self.cfg, self.now(2026, 12, 26, 10, 0))
        self.assertTrue(fwd)  # provisional holidays are re-checked for a day
        src = FakeSource(latest=(make_rows("2026-12-25", 3), 3))
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 26, 10, 0))
        self.assertEqual(state["dates"]["2026-12-25"]["status"], "complete")

    def test_duplicates_removed(self):
        rows = make_rows("2026-12-24", 3) + make_rows("2026-12-24", 3)
        state = collect.load_state()
        collect.record_day(state, self.cfg, date(2026, 12, 24), rows, 3)
        self.assertEqual(state["dates"]["2026-12-24"]["rows"], 3)


class DateFieldTests(Base):
    def test_date_taken_from_trade_time_when_no_business_date(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 3, key="tradeTime"), 3))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 9, 0))
        self.assertEqual(state["dates"]["2026-12-24"]["status"], "complete")

    def test_date_from_market_status_when_rows_have_none(self):
        rows = [{"contractId": f"{i}", "stockSymbol": "X"} for i in range(3)]
        src = FakeSource(latest=(rows, 3), asof="2026-12-24T15:00:00")
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 9, 0))
        self.assertEqual(state["dates"]["2026-12-24"]["status"], "complete")

    def test_unrecognisable_rows_raise_loudly(self):
        rows = [{"contractId": "1", "stockSymbol": "X"}]
        src = FakeSource(latest=(rows, 1), asof=None)
        state = collect.load_state()
        with self.assertRaises(collect.DataFormatError):
            collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 9, 0))


class BackfillTests(Base):
    def test_backfill_walks_all_days_and_marks_holidays(self):
        by_date = {"2026-12-14": (make_rows("2026-12-14", 3), 3),
                   "2026-12-15": (make_rows("2026-12-15", 4), 4),
                   "2026-12-17": (make_rows("2026-12-17", 2), 2)}  # 16th: no data
        src = FakeSource(latest=(make_rows("2026-12-18", 1), 1), by_date=by_date)
        state = collect.load_state()
        collect.run(self.cfg, state, src, self.now(2026, 12, 19, 10, 0))
        self.assertTrue(state["backfill_supported"])
        st = {k: v["status"] for k, v in state["dates"].items()}
        self.assertEqual(st["2026-12-14"], "complete")
        self.assertEqual(st["2026-12-15"], "complete")
        self.assertEqual(st["2026-12-16"], "holiday")
        self.assertEqual(st["2026-12-17"], "complete")
        self.assertEqual(st["2026-12-18"], "complete")  # NEPSE's latest day, collected by the daily path
        self.assertTrue((collect.ROOT / "2026" / "2026_12_15_floorsheet.csv").exists())
        _, queue = collect.compute_work(state, self.cfg, self.now(2026, 12, 19, 10, 5))
        self.assertEqual(queue, [])

    def test_probe_turns_backfill_off_when_date_ignored(self):
        src = FakeSource(latest=(make_rows("2026-12-18", 3), 3), honours_date=False)
        state = collect.load_state()
        collect.run(self.cfg, state, src, self.now(2026, 12, 19, 10, 0))
        self.assertIs(state["backfill_supported"], False)
        self.assertEqual(state["backfill_tested"], "2026-12-19")
        self.assertIn("probe", state["last_run"])
        done = {k for k, v in state["dates"].items() if v["status"] == "complete"}
        self.assertEqual(done, {"2026-12-18"})  # the latest day is still saved, under its own date

    def test_backfill_is_retested_after_a_month_and_for_old_states(self):
        today = date(2026, 12, 27)
        old = {"backfill_supported": False, "dates": {}}  # state written before retesting existed
        self.assertIsNone(collect.effective_backfill(old, self.cfg, today))
        recent = {"backfill_supported": False, "backfill_tested": "2026-12-20", "dates": {}}
        self.assertIs(collect.effective_backfill(recent, self.cfg, today), False)
        stale = {"backfill_supported": False, "backfill_tested": "2026-11-20", "dates": {}}
        self.assertIsNone(collect.effective_backfill(stale, self.cfg, today))


class StorageTests(Base):
    def test_compressed_file_name_and_recorded_plain_size(self):
        cfg = dict(self.cfg, compress=True)
        state = collect.load_state()
        collect.record_day(state, cfg, date(2026, 12, 24), make_rows("2026-12-24", 20), 20)
        f = collect.ROOT / "2026" / "2026_12_24_floorsheet.csv.gz"
        self.assertTrue(f.exists())
        plain = gzip.decompress(f.read_bytes())
        self.assertEqual(state["dates"]["2026-12-24"]["csv_bytes"], len(plain))
        self.assertTrue(plain.startswith(b"businessDate,stockSymbol"))

    def test_default_config_compresses(self):
        self.assertTrue(collect.DEFAULTS["compress"])


class VerifyTests(Base):
    def test_unaccounted_day_is_reported(self):
        state = collect.load_state()
        state["tracking_since"] = "2026-12-14"
        state["dates"]["2026-12-14"] = {"status": "complete", "rows": 1}
        self.assertEqual(collect.cmd_verify(self.cfg, state, self.now(2026, 12, 19, 10, 0)), 1)

    def test_all_accounted_is_ok(self):
        state = collect.load_state()
        state["tracking_since"] = "2026-12-14"
        for d in ("14", "15", "16", "17", "18"):
            state["dates"][f"2026-12-{d}"] = {"status": "complete", "rows": 1}
        collect.save_state(state)
        state = collect.load_state()
        self.assertEqual(collect.cmd_verify(self.cfg, state, self.now(2026, 12, 19, 10, 0)), 0)

    def test_stale_data_is_reported(self):
        state = collect.load_state()
        state["tracking_since"] = "2026-11-01"
        state["data_through"] = "2026-11-10"
        for i in range(1, 31):
            state["dates"][f"2026-11-{i:02d}"] = {"status": "holiday"}
        for i in range(1, 29):
            state["dates"][f"2026-12-{i:02d}"] = {"status": "holiday"}
        self.assertEqual(collect.cmd_verify(self.cfg, state, self.now(2026, 12, 29, 10, 0)), 1)


class FlakyClient:
    """Fake nepse.Nepse whose server returns errors for some pages, like NEPSE did on 26 Dec 2026."""
    api_end_points = {"floor_sheet": "/api/floorsheet"}

    def __init__(self, pages, fail_plan):
        self.pages, self.fail_plan, self.calls = pages, dict(fail_plan), []
        self.client = None

    def getPOSTPayloadIDForFloorSheet(self):
        return 1

    def requestPOSTAPI(self, url, payload_generator):
        page = int(url.split("&page=")[1]) if "&page=" in url else 0
        self.calls.append(page)
        if self.fail_plan.get(page, 0) > 0:
            self.fail_plan[page] -= 1
            raise RuntimeError("404 nginx")
        return {"floorsheets": {"content": self.pages[page], "totalElements": 7, "totalPages": len(self.pages)}}


class SourceResilienceTests(Base):
    def _source(self, client):
        src = object.__new__(collect.NepseSource)
        src.cfg, src.n, src._http2, src._pages = self.cfg, client, True, {}
        patcher = mock.patch.object(collect.time, "sleep", lambda *_: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        src._switch_protocol = lambda: None  # no real httpx client in tests
        return src

    def test_failed_pages_are_retried_without_refetching_good_pages(self):
        pages = [make_rows("2026-12-24", 3, 1), make_rows("2026-12-24", 2, 10), make_rows("2026-12-24", 2, 20)]
        client = FlakyClient(pages, {1: 8})  # page 1 fails more than one full retry cycle
        src = self._source(client)
        rows, total = src.fetch(None)
        self.assertEqual((len(rows), total), (7, 7))
        self.assertEqual(client.calls.count(0), 1)  # page 0 downloaded once only
        self.assertEqual(client.calls.count(2), 1)  # page 2 downloaded once only

    def test_gives_up_with_error_when_a_page_never_works_and_keeps_the_rest(self):
        pages = [make_rows("2026-12-24", 3, 1), make_rows("2026-12-24", 4, 10)]
        client = FlakyClient(pages, {1: 10_000})
        src = self._source(client)
        with self.assertRaises(RuntimeError):
            src.fetch(None)
        self.assertIn(0, src._pages["latest"])  # kept for the next attempt in this run

    def test_empty_response_means_no_trades(self):
        client = FlakyClient([[]], {})
        src = self._source(client)
        self.assertEqual(src.fetch(date(2026, 12, 25)), ([], 0))


if __name__ == "__main__":
    unittest.main()
