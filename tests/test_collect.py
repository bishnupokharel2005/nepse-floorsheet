"""Offline tests with a fake NEPSE source (no network needed).

    python -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collect  # noqa: E402

NPT = collect.NPT


def make_rows(day, n, start=1):
    return [{"businessDate": day, "stockSymbol": "UPCL", "contractId": f"{day.replace('-', '')}{i:06d}",
             "contractQuantity": 10, "contractRate": 345, "contractAmount": 3450,
             "tradeTime": f"{day}T14:59:59"} for i in range(start, start + n)]


class FakeSource:
    def __init__(self, latest=None, by_date=None, honours_date=True, open_=False):
        self.latest, self.by_date = latest, by_date or {}
        self.honours_date, self.open_ = honours_date, open_
        self.calls = []

    def market_open(self):
        return self.open_

    def fetch(self, d=None):
        self.calls.append(d)
        if d is None:
            rows, total = self.latest if self.latest else ([], 0)
            return list(rows), total
        if not self.honours_date:
            rows, total = self.latest
            return list(rows), total
        rows, total = self.by_date.get(d.isoformat(), ([], 0))
        return list(rows), total


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._orig = (collect.ROOT, collect.STATE_PATH)
        collect.ROOT, collect.STATE_PATH = root, root / "state" / "status.json"
        self.cfg = dict(collect.DEFAULTS, backfill_start="2026-12-14", request_pause_seconds=0)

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

    def test_nothing_due_before_3pm(self):
        state = collect.load_state()
        fwd, _ = collect.compute_work(state, self.cfg, self.now(2026, 12, 23, 11, 0))
        self.assertFalse(fwd)
        fwd, _ = collect.compute_work(state, self.cfg, self.now(2026, 12, 23, 15, 0))
        self.assertTrue(fwd)


class ForwardTests(Base):
    def test_file_named_after_trade_date_not_run_date(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 9, 0))
        f = collect.ROOT / "2026" / "2026_12_24_floorsheet.csv"
        self.assertTrue(f.exists())
        self.assertEqual(state["dates"]["2026-12-24"]["status"], "complete")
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
        self.assertEqual(src.calls, [])

    def test_holiday_recorded_after_grace_hour(self):
        src = FakeSource(latest=(make_rows("2026-12-24", 5), 5))
        state = collect.load_state()
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 24, 15, 30))
        collect.run_forward(state, self.cfg, src, self.now(2026, 12, 25, 18, 30))  # Fri: no new data
        self.assertEqual(state["dates"]["2026-12-25"]["status"], "holiday")
        fwd, _ = collect.compute_work(state, self.cfg, self.now(2026, 12, 25, 18, 45))
        self.assertFalse(fwd)

    def test_duplicates_removed(self):
        rows = make_rows("2026-12-24", 3) + make_rows("2026-12-24", 3)
        state = collect.load_state()
        collect.record_day(state, self.cfg, date(2026, 12, 24), rows, 3)
        self.assertEqual(state["dates"]["2026-12-24"]["rows"], 3)


class BackfillTests(Base):
    def test_backfill_walks_all_days_and_marks_holidays(self):
        by_date = {"2026-12-14": (make_rows("2026-12-14", 3), 3),
                   "2026-12-15": (make_rows("2026-12-15", 4), 4),
                   "2026-12-17": (make_rows("2026-12-17", 2), 2)}  # 16th, 18th: no data
        src = FakeSource(latest=(make_rows("2026-12-18", 1), 1), by_date=by_date)
        state = collect.load_state()
        collect.run(self.cfg, state, src, self.now(2026, 12, 19, 10, 0))
        self.assertTrue(state["backfill_supported"])
        st = {k: v["status"] for k, v in state["dates"].items()}
        self.assertEqual(st["2026-12-14"], "complete")
        self.assertEqual(st["2026-12-15"], "complete")
        self.assertEqual(st["2026-12-16"], "holiday")
        self.assertEqual(st["2026-12-17"], "complete")
        self.assertEqual(st["2026-12-18"], "holiday")
        self.assertTrue((collect.ROOT / "2026" / "2026_12_15_floorsheet.csv").exists())
        _, queue = collect.compute_work(state, self.cfg, self.now(2026, 12, 19, 10, 5))
        self.assertEqual(queue, [])

    def test_probe_turns_backfill_off_when_date_ignored(self):
        src = FakeSource(latest=(make_rows("2026-12-18", 3), 3), honours_date=False)
        state = collect.load_state()
        collect.run(self.cfg, state, src, self.now(2026, 12, 19, 10, 0))
        self.assertIs(state["backfill_supported"], False)
        self.assertEqual(state["dates"], {})  # nothing mislabelled
        self.assertFalse(list(collect.ROOT.glob("20*/*")))

    def test_compress_option_names_gz(self):
        cfg = dict(self.cfg, compress=True)
        state = collect.load_state()
        collect.record_day(state, cfg, date(2026, 12, 24), make_rows("2026-12-24", 2), 2)
        self.assertTrue((collect.ROOT / "2026" / "2026_12_24_floorsheet.csv.gz").exists())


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
        from unittest import mock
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
