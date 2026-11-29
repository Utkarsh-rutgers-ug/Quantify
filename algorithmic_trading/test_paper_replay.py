import sqlite3
import unittest
from datetime import datetime
from paper_replay import ledger, step, relevant

class DecisionTest(unittest.TestCase):
    def test_fill_requires_later_market_observation(self):
        c=sqlite3.connect(":memory:")
        ledger(c)
        stamp=int(datetime.fromisoformat("2026-11-19T15:00:00+00:00").timestamp())
        for t,observed,price,fresh in [(stamp,stamp,100,True),(stamp+300,stamp-1,101,True),
                                       (stamp+600,stamp+600,102,True),(stamp+600,stamp+600,102,True)]:
            step(c,"live","AAPL",t,observed,price,price,.01,"Apple headline",fresh,observed)
        self.assertEqual(c.execute("select action,fill,held from decision order by stamp").fetchall(),
                         [("BUY",None,0),("BUY",None,0),("BUY","BUY",48)])
        self.assertAlmostEqual(c.execute("select min(cash) from decision").fetchone()[0],100000-48*102*1.0005)

    def test_same_day_add_trim_and_exit(self):
        c = sqlite3.connect(":memory:")
        ledger(c)
        start = int(datetime.fromisoformat("2026-11-19T15:00:00+00:00").timestamp())
        for i, move in enumerate([.01, .01, -.01, -.01, 0]):
            t = start + 300*i
            step(c,"live","AAPL",t,t,100,100,move,"Apple headline",True,t)
        self.assertEqual(c.execute("select fill_qty,held from decision order by stamp").fetchall(),
                         [(0,0),(49,49),(49,98),(50,48),(48,0)])
        self.assertAlmostEqual(c.execute("select cash from decision order by stamp desc limit 1").fetchone()[0],
                               100000 - 98*100*.001)

    def test_stale_data_and_unrelated_news(self):
        c=sqlite3.connect(":memory:")
        ledger(c)
        self.assertIsNone(relevant("A",["A busy earnings week"]))
        step(c,"live","AAPL",1000,0,None,None,.03,"Apple earnings",False,0)
        self.assertEqual(c.execute("select action,fill from decision").fetchone(),("HOLD",None))


class ArchiveRoutesTest(unittest.TestCase):
    """The explorer reads the Quantitator ledger through these routes; they must never write to it."""

    def test_decisions_filter_and_overview(self):
        import os, tempfile
        from pathlib import Path
        from unittest.mock import patch
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
        import paper_replay
        from research import replay_archive
        from app import create_app
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "quantitator.sqlite"
            with patch.object(replay_archive, "DB", path), patch.object(paper_replay, "DB", path):
                c = replay_archive.connection()
                ledger(c)
                stamp = int(datetime.fromisoformat("2026-11-19T15:00:00+00:00").timestamp())
                for i, move in enumerate([.01, .01, 0]):
                    step(c, "live", "AAPL", stamp + 300*i, stamp + 300*i, 100, 100, move, "Apple headline", True, stamp + 300*i)
                c.commit(); c.close()
                before = path.read_bytes()
                client = create_app().test_client()
                buys = client.get("/api/quantitator/decisions?action=buy&ticker=aapl").get_json()
                tables = client.get("/api/overview").get_json()["tables"]
                run = client.get("/api/quantitator/portfolio?mode=live").get_json()
                page = client.get("/quantitator")
            self.assertEqual(buys["total"], 2)
            self.assertEqual({d["action"] for d in buys["decisions"]}, {"BUY"})
            self.assertEqual(buys["decisions"][0]["stamp"], "2026-11-19T15:05:00Z")
            self.assertIn({"database": "quantitator", "table": "decision", "rows": 3,
                           "first_at": "2026-11-19T15:00:00Z", "last_at": "2026-11-19T15:10:00Z"}, tables)
            self.assertEqual(page.status_code, 200)
            self.assertEqual((run["start"], run["decisions"], len(run["curve"]), len(run["fills"])), (100000, 3, 3, 2))
            # 49 shares bought at 100 each, then 49 more; both still valued at 100, less the costs.
            held = run["accounts"][0]
            self.assertEqual(held["held"], 98)
            self.assertAlmostEqual(run["curve"][-1][1], round(held["value"], 2))
            self.assertLess(held["gain"], 0)
            self.assertEqual(path.read_bytes(), before)
