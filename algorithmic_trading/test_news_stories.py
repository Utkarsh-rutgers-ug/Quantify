"""Stories: copies of a headline grouped across outlets, outlet names, scope, paging, ledger reads and the market clock."""
import os
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["FINNHUB_API_KEY"] = "offline-test-token"

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from app import create_app
from models import db, NewsArticle
from news_view import group, outlet, page, raw_names, story_key, tier


def article(id, title, source, minute, summary="", day=24):
    return {"id": id, "title": title, "source": source, "url": f"https://example.com/{id}", "summary": summary,
            "topic": "Earnings", "published_at": f"2026-12-{day}T14:{minute:02d}:00Z", "retrieved_at": f"2026-12-{day}T14:{minute:02d}:30Z"}


def read(ticker, strength, acted=False, direction="positive"):
    return {"ticker": ticker, "direction": direction, "strength": strength, "acted": acted}


class StoryTests(unittest.TestCase):
    def test_copies_of_a_headline_share_a_key(self):
        self.assertEqual(story_key("Nvidia’s “Big” Week: What Now?"), story_key("NVIDIA's \"big\" week - what now"))
        self.assertNotEqual(story_key("Nvidia rises"), story_key("Nvidia falls"))

    def test_outlets_go_by_one_name_and_a_tier(self):
        self.assertEqual(outlet("Yahoo! Finance Canada"), "Yahoo Finance")
        self.assertEqual(outlet("SeekingAlpha"), "Seeking Alpha")
        self.assertEqual(tier(outlet("CNBC — Top News")), "wire")
        self.assertEqual(tier("Oskaloosa Herald"), "other")
        self.assertIn("Bloomberg.com", raw_names())
        self.assertNotIn("Oskaloosa Herald", raw_names())

    def test_a_story_leads_with_its_first_copy_and_keeps_every_id(self):
        stories = group([
            article(3, "Chip stocks to own in 2027", "Yahoo", 20, "Longer summary from a copy"),
            article(2, "Chip stocks to own in 2027", "Yahoo Finance", 20),
            article(4, "Fed holds rates", "Reuters", 15),
            article(1, "Chip Stocks To Own In 2027", "The Motley Fool", 0, "Short"),
        ], reads={1: [read("NVDA", 1)], 3: [read("NVDA", 3), read("AMD", 1, direction="neutral")]})
        self.assertEqual([s["title"] for s in stories], ["Fed holds rates", "Chip Stocks To Own In 2027"])
        chips = stories[1]
        self.assertEqual(chips["copies"], 3)
        self.assertEqual(sorted(chips["article_ids"]), [1, 2, 3])
        self.assertEqual([o["name"] for o in chips["outlets"]], ["Motley Fool", "Yahoo Finance"])
        self.assertEqual(chips["summary"], "Longer summary from a copy")
        self.assertEqual(chips["retrieved_at"], "2026-12-24T14:00:30Z")
        self.assertEqual([(r["ticker"], r["strength"]) for r in chips["reads"]], [("NVDA", 3), ("AMD", 1)])

    def test_on_equal_strength_the_read_the_engine_acted_on_is_kept(self):
        stories = group([article(2, "Oil slips", "Reuters", 10), article(1, "Oil slips", "Bloomberg", 5)],
                        reads={1: [read("XOM", 2)], 2: [read("XOM", 2, acted=True)]})
        self.assertTrue(stories[0]["reads"][0]["acted"])

    def test_a_headline_back_days_later_is_a_new_story(self):
        stories = group([article(2, "Markets wrap", "Reuters", 10, day=24), article(1, "Markets wrap", "Reuters", 10, day=20)])
        self.assertEqual(len(stories), 2)
        self.assertEqual(len({s["key"] for s in stories}), 2)

    def test_a_page_never_ends_inside_a_second(self):
        rows = [article(i, f"Story {i}", "Reuters", 0) for i in (3, 2, 1)] + [article(0, "Earlier", "Reuters", 0, day=23)]
        times = [r["published_at"] for r in rows]
        shown, next_before = page(rows, times, 1, False)
        self.assertEqual([a["id"] for a in shown], [3, 2, 1])
        self.assertEqual(next_before, "2026-12-24T14:00:00Z")
        shown, next_before = page(rows, times, 10, False)
        self.assertEqual(len(shown), 4)
        self.assertIsNone(next_before)


def ledger(path, rows):
    c = sqlite3.connect(path)
    c.execute("create table judgment(mode text, article text, ticker text, title text, source text, published integer, "
              "judged integer, direction text, strength integer, lasting integer, topic text, acted integer, outcome real)")
    c.execute("create table snapshot(mode text, stamp integer)")
    c.executemany("insert into judgment values (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()


class StoryRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        rows = [("Chip stocks to own in 2027", "Yahoo", 20), ("Chip stocks to own in 2027", "Nasdaq", 21),
                ("Fed holds rates", "Reuters", 15), ("County fair opens", "Oskaloosa Herald", 10),
                ("Oil slips", "Bloomberg.com", 5)]
        for i, (title, source, minute) in enumerate(rows, 1):
            db.session.add(NewsArticle(identity=f"id-{i}", source_id="finnhub", source_name=source, feed_url="x",
                                       url=f"https://example.com/{i}", title=title, summary=f"About {title.lower()}",
                                       published_at=datetime(2026, 12, 24, 14, minute), retrieved_at=datetime(2026, 12, 24, 15)))
        db.session.commit()
        self.client = self.app.test_client()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = Path(folder.name) / "quantitator.sqlite"
        at = lambda minute: datetime(2026, 12, 24, 14, minute, tzinfo=timezone.utc).timestamp()
        ledger(self.ledger, [
            ("live-v9", "1", "NVDA", "Chip stocks to own in 2027", "Yahoo", at(20), at(22), "positive", 2, 1, "Earnings", 0, None),
            ("live-v9", "3", "SPY", "Fed holds rates", "Reuters", at(15), at(16), "neutral", 1, 0, "Macro", 0, None),
            ("test-v9", "https://archive.example/a", "MSFT", "Archive headline", "Barron's", at(1), at(2), "negative", 3, 1, "Markets", 1, -0.01),
            ("test-v9", "saved-5", "XOM", "Oil slips", "Bloomberg.com", at(5), at(6), "negative", 2, 0, "Energy | Oil", 0, None),
        ])
        ledger_file = patch("paper_replay.DB", self.ledger)
        ledger_file.start()
        self.addCleanup(ledger_file.stop)

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def stories(self, query=""):
        response = self.client.get(f"/api/news/stories?mode=live-v9&{query}")
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_market_scope_groups_copies_and_leaves_out_local_papers(self):
        data = self.stories()
        self.assertEqual([s["title"] for s in data["stories"]], ["Chip stocks to own in 2027", "Fed holds rates", "Oil slips"])
        self.assertEqual(data["stories"][0]["copies"], 2)
        self.assertEqual(data["stories"][0]["reads"][0]["ticker"], "NVDA")
        self.assertIn("County fair opens", [s["title"] for s in self.stories("scope=all")["stories"]])

    def test_pages_follow_next_before_without_repeats(self):
        first = self.stories("limit=2")
        self.assertEqual(len(first["stories"]), 2)
        rest = self.stories(f"limit=2&before={first['next_before']}")
        self.assertEqual([s["title"] for s in rest["stories"]], ["Oil slips"])
        self.assertIsNone(rest["next_before"])

    def test_read_mode_shows_the_ledger_reads_and_searches_them(self):
        live = self.stories("read=1")
        self.assertEqual([s["title"] for s in live["stories"]], ["Chip stocks to own in 2027", "Fed holds rates"])
        self.assertEqual(live["stories"][0]["summary"], "About chip stocks to own in 2027")
        self.assertEqual([s["title"] for s in self.stories("read=1&q=fed")["stories"]], ["Fed holds rates"])
        self.assertEqual([s["title"] for s in self.stories("read=1&direction=neutral")["stories"]], ["Fed holds rates"])

    def test_test_ledgers_keep_archive_reads_and_link_saved_copies(self):
        data = self.client.get("/api/news/stories?mode=test-v9&read=1").json["stories"]
        self.assertEqual([s["title"] for s in data], ["Oil slips", "Archive headline"])
        oil, archive = data
        self.assertEqual(oil["url"], "https://example.com/5")
        self.assertEqual(oil["reads"][0]["ticker"], "XOM")
        self.assertEqual(archive["url"], "https://archive.example/a")
        self.assertTrue(archive["reads"][0]["acted"])

    def test_bad_filters_are_refused(self):
        for query in ("limit=0", "limit=x", "scope=local", "direction=up", "ticker=$$"):
            self.assertEqual(self.client.get(f"/api/news/stories?{query}").status_code, 400, query)

    def test_clock_names_the_session(self):
        from importlib.util import find_spec
        from zoneinfo import ZoneInfo
        ny = ZoneInfo("America/New_York")
        cases = [(datetime(2026, 12, 23, 9, 0, tzinfo=ny), "pre"), (datetime(2026, 12, 23, 10, 0, tzinfo=ny), "regular"),
                 (datetime(2026, 12, 23, 17, 0, tzinfo=ny), "post"), (datetime(2026, 12, 26, 11, 0, tzinfo=ny), "closed")]
        if find_spec("quantitator"):  # holidays come from the private engine's calendar
            cases.append((datetime(2026, 12, 25, 11, 0, tzinfo=ny), "closed"))
        for when, expected in cases:
            class Frozen(datetime):
                @classmethod
                def now(cls, tz=None):
                    return when
            with patch("routes.datetime", Frozen):
                self.assertEqual(self.client.get("/api/clock").json["session"], expected, when)


if __name__ == "__main__":
    unittest.main()
