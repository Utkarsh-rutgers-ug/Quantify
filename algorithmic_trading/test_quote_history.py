"""Offline checks for quote storage, the chart window, the watchlist and trade pricing."""
import os
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["FINNHUB_API_KEY"] = "offline-test-token"

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import create_app
from models import db, Price, QuoteSample, WatchedTicker, utcnow
from finnhub_api import FinnhubError, FinnhubQuote
import services


def fake_quote(ticker, token, price=190.0, market=1795813200, fetched=None):
    return FinnhubQuote(ticker=ticker, price=price, open=188.0, high=192.0, low=187.5,
                        previous_close=189.0, change=1.0, change_percent=0.53,
                        provider_timestamp=market, fetched_at=fetched or utcnow())


class QuoteHistoryTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        self.client = self.app.test_client()
        self.start = datetime(2026, 10, 5, 14)

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def add_samples(self, count, step, ticker="AAPL"):
        db.session.add_all([QuoteSample(ticker=ticker, timestamp=self.start + step * i, price=180 + i % 5)
                            for i in range(count)])
        db.session.commit()

    def test_unchanged_quote_is_not_stored_twice(self):
        with patch("services.get_quote", fake_quote):
            first = services.fetch_and_store_quote("AAPL")
            again = services.fetch_and_store_quote("AAPL")
        self.assertEqual(QuoteSample.query.count(), 1)
        self.assertEqual((first["market_time"], again["fetched_at"]), ("2026-11-27T21:00:00Z", first["fetched_at"]))
        with patch("services.get_quote", lambda ticker, token: fake_quote(ticker, token, price=191.0)):
            services.fetch_and_store_quote("AAPL")
        self.assertEqual(QuoteSample.query.count(), 2)

    def test_reading_never_watches_or_fetches(self):
        with patch("services.get_quote", side_effect=AssertionError("GET must not call Finnhub")):
            self.assertEqual(self.client.get("/api/quote/MSFT").status_code, 404)
            self.assertEqual(self.client.get("/api/chart/MSFT?range=all").json["points"], [])
            for bad in ("%20", "AAPL;DROP", "A" * 30):
                self.assertEqual(self.client.get(f"/api/chart/{bad}").status_code, 400)
        self.assertEqual(WatchedTicker.query.count(), 0)

    def test_watchlist_add_list_remove_keeps_history(self):
        with patch("services.get_quote", side_effect=FinnhubError("No quote")):
            self.assertEqual(self.client.post("/api/watchlist", json={"ticker": "ZZZZ"}).status_code, 502)
        with patch("services.get_quote", fake_quote):
            self.assertEqual(self.client.post("/api/watchlist", json={"ticker": "aapl"}).status_code, 201)
        row = self.client.get("/api/watchlist").json["watchlist"][0]
        self.assertEqual((row["ticker"], row["samples"]), ("AAPL", 1))
        self.assertTrue(row["first_sample_at"].endswith("Z"))
        self.assertEqual(self.client.delete("/api/watchlist/AAPL").json["watchlist"], [])
        self.assertEqual(self.client.delete("/api/watchlist/AAPL").status_code, 404)
        self.assertEqual(QuoteSample.query.count(), 1)

    def test_named_range_ends_at_newest_stored_point(self):
        self.add_samples(10, timedelta(hours=5))
        db.session.add(Price(ticker="AAPL", timestamp=self.start - timedelta(days=20),
                             open=170, high=172, low=169, close=171))
        db.session.commit()
        day = self.client.get("/api/chart/AAPL?range=24h").json
        self.assertEqual((day["raw_points"], day["sample_count"], day["thinned"]), (5, 10, False))
        self.assertEqual(day["end"], day["last_at"])
        everything = self.client.get("/api/chart/AAPL?range=all").json
        self.assertEqual([p["source"] for p in everything["points"][:2]], ["hourly bar", "sampled"])
        self.assertEqual(everything["points"][0]["timestamp"], "2026-09-15T14:00:00Z")

    def test_dense_window_is_thinned_but_spikes_and_zoom_survive(self):
        self.add_samples(5000, timedelta(seconds=30))
        spike = QuoteSample.query.filter_by(timestamp=self.start + timedelta(seconds=30 * 2501)).one()
        spike.price = 999
        db.session.commit()
        wide = self.client.get("/api/chart/AAPL?range=all").json
        self.assertTrue(wide["thinned"])
        self.assertEqual(wide["raw_points"], 5000)
        self.assertLessEqual(len(wide["points"]), services.MAX_POINTS + 2)
        self.assertEqual(max(p["close"] for p in wide["points"]), 999)
        ms = int((self.start - datetime(1970, 1, 1)).total_seconds() * 1000)
        zoomed = self.client.get(f"/api/chart/AAPL?start={ms}&end=2026-10-05T14:10:00Z").json
        self.assertEqual((zoomed["raw_points"], zoomed["thinned"]), (21, False))
        self.assertEqual(self.client.get("/api/chart/AAPL?start=yesterday").status_code, 400)

    def test_compaction_keeps_first_and_last_of_each_run(self):
        prices = [100, 100, 100, 100, 101, 101, 102, 100, 100, 100]
        db.session.add_all([QuoteSample(ticker="AAPL", timestamp=self.start + timedelta(seconds=30 * i), price=p)
                            for i, p in enumerate(prices)])
        db.session.add_all([QuoteSample(ticker="MSFT", timestamp=self.start + timedelta(seconds=30 * i), price=100)
                            for i in range(3)])
        db.session.commit()
        self.assertEqual(services.compact_quotes(), 4)
        kept = [s.price for s in QuoteSample.query.filter_by(ticker="AAPL").order_by(QuoteSample.timestamp)]
        self.assertEqual(kept, [100, 100, 101, 101, 102, 100, 100])

    def test_stale_price_is_refreshed_before_a_fill_or_the_order_refused(self):
        user = services.create_user_with_account("Quote Tester", "quote@test.local")
        db.session.add(QuoteSample(ticker="AAPL", price=150, timestamp=utcnow() - timedelta(days=7)))
        db.session.commit()
        order = dict(user_id=user.id, ticker="AAPL", side="BUY", quantity=1)
        with patch("services.get_quote", side_effect=FinnhubError("Finnhub connection failed.")):
            self.assertEqual(self.client.post("/api/trades", json=order).status_code, 502)
            self.assertEqual(self.client.post("/api/trades", json=dict(order, ticker="NOPE")).status_code, 502)
        self.assertEqual(services.get_account(user.id).cash_balance, 100000)
        with patch("services.get_quote", fake_quote):
            fresh = self.client.post("/api/trades", json=order).json
        self.assertEqual((fresh["price"], fresh["price_as_of"]), (190.0, "2026-11-27T21:00:00Z"))
        with patch("services.get_quote", side_effect=AssertionError("a price under a minute old is not fetched again")):
            self.assertEqual(self.client.post("/api/trades", json=order).status_code, 200)

    def test_a_sample_sits_at_its_market_time_and_a_quiet_stretch_keeps_both_ends(self):
        # Fixed fetch times: the quiet stretch runs from the first quote to the last collection, then the price moves.
        with patch("services.get_quote", lambda ticker, token: fake_quote(ticker, token, fetched=self.start + timedelta(days=59))):
            self.client.post("/api/watchlist", json={"ticker": "AAPL"})
        seen = self.start + timedelta(days=60)
        WatchedTicker.query.one().last_sampled_at = seen
        db.session.commit()
        moved = lambda ticker, token: fake_quote(ticker, token, price=191.0, market=1795816800, fetched=self.start + timedelta(days=61))
        with patch("services.get_quote", moved):
            services.fetch_and_store_quote("AAPL")
        self.assertEqual([(s.price, s.timestamp == seen) for s in QuoteSample.query.order_by(QuoteSample.id)],
                         [(190.0, False), (190.0, True), (191.0, False)])
        chart = self.client.get("/api/chart/AAPL?start=2026-11-27T21:30:00Z&end=2026-11-27T22:00:00Z").json
        self.assertEqual([(p["timestamp"], p["close"]) for p in chart["points"]], [("2026-11-27T22:00:00Z", 191.0)])
        self.assertGreater(chart["points"][0]["fetched_at"], "2026-11-28")
        self.assertEqual(self.client.get("/api/watchlist").json["watchlist"][0]["last_sample_at"], chart["last_at"])

    def test_equity_curve_edges(self):
        user = services.create_user_with_account("Curve", "curve@test.local", 5000)
        empty = self.client.get(f"/api/performance?user_id={user.id}").json
        self.assertEqual(empty["summary"]["equity_start"], 5000)
        self.assertEqual({p["equity"] for p in empty["curve"]}, {5000})
        self.add_samples(1, timedelta(0))
        services.submit_trade(user.id, "AAPL", "BUY", 10, when=self.start)
        db.session.add(QuoteSample(ticker="AAPL", timestamp=self.start + timedelta(days=1), price=190))
        db.session.commit()
        later = self.client.get(f"/api/performance?user_id={user.id}&start=2026-10-20T00:00:00Z").json
        self.assertEqual(later["curve"], [{"timestamp": "2026-10-20T00:00:00Z", "equity": 5100}])
        self.assertEqual(later["summary"]["equity_end"], services.get_portfolio_summary(user.id)["total_equity"])


if __name__ == "__main__":
    unittest.main()
