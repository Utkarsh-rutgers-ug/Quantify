import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from unittest.mock import patch

import requests
from flask import Flask

import finnhub_api
import finnhub_budget
import news
import quote_sampler


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


def take_many(count):
    import finnhub_budget
    return sum(finnhub_budget.take("trading") for _ in range(count))


class BudgetTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = os.path.join(folder.name, "budget.sqlite")
        self.clock = Clock()
        for target in (patch.dict(os.environ, {"FINNHUB_BUDGET_FILE": self.file, "FINNHUB_PER_MINUTE": "20"}),
                       patch.object(finnhub_budget, "time", self.clock)):
            target.start()
            self.addCleanup(target.stop)

    def calls(self):
        return sqlite3.connect(self.file).execute("select count(*) from call").fetchone()[0]

    def test_each_kind_stops_at_its_own_line(self):
        self.assertEqual(sum(finnhub_budget.take("background") for _ in range(8)), 5)
        self.assertEqual(sum(finnhub_budget.take("news") for _ in range(15)), 10)
        self.assertEqual(sum(finnhub_budget.take("trading") for _ in range(8)), 5)
        self.assertFalse(finnhub_budget.take("background"))
        self.assertEqual(self.calls(), 20)

    def test_calls_age_out_after_a_minute(self):
        for _ in range(20):
            self.assertTrue(finnhub_budget.take("trading"))
            self.clock.now += 1
        self.assertFalse(finnhub_budget.take("trading"))
        self.clock.now = 1_800_000_060.1  # the first call is now over a minute old
        self.assertTrue(finnhub_budget.take("trading"))
        self.assertFalse(finnhub_budget.take("trading"))

    def test_a_download_waits_for_room_but_not_past_its_wait(self):
        for _ in range(20):
            finnhub_budget.take("trading")
            self.clock.now += 1
        self.clock.now = 1_800_000_058.0
        self.assertFalse(finnhub_budget.take("news", wait=1))
        self.assertEqual(self.clock.now, 1_800_000_058.0)
        self.assertTrue(finnhub_budget.take("news", wait=8))  # six calls must age out: the sixth at 65 s
        self.assertGreaterEqual(self.clock.now, 1_800_000_065.0)

    def test_a_refusal_fills_the_budget_for_a_while(self):
        with self.assertLogs("finnhub_budget", "WARNING"):
            finnhub_budget.refused("trading")
        self.assertFalse(finnhub_budget.take("trading"))
        self.clock.now += finnhub_budget.COOL + 0.1
        self.assertTrue(finnhub_budget.take("trading"))

    def test_another_process_holding_the_file_means_no_within_the_wait(self):
        finnhub_budget.take("trading")
        holder = sqlite3.connect(self.file, isolation_level=None)
        holder.execute("begin immediate")
        with patch.object(finnhub_budget, "time", time):
            started = time.monotonic()
            self.assertFalse(finnhub_budget.take("trading"))
            self.assertLess(time.monotonic() - started, 0.5)
            started = time.monotonic()
            self.assertFalse(finnhub_budget.take("news", wait=0.5))
            self.assertTrue(0.45 <= time.monotonic() - started < 1.5)
            holder.execute("rollback")
            self.assertEqual(self.calls(), 1)
            self.assertTrue(finnhub_budget.take("trading"))
        self.assertEqual(self.calls(), 2)

    def test_the_limit_is_read_when_used_and_kept_within_one_to_sixty(self):
        for value, limit in (("500", 60), ("0", 1), ("", 55), ("30", 30)):
            with patch.dict(os.environ, {"FINNHUB_PER_MINUTE": value}):
                self.assertEqual(finnhub_budget.lines()["trading"], limit)
        self.assertEqual(finnhub_budget.lines(), {"trading": 20, "news": 15, "background": 5})

    def test_off_without_a_file(self):
        with patch.dict(os.environ, {"FINNHUB_BUDGET_FILE": ""}):
            self.assertTrue(all(finnhub_budget.take("background") for _ in range(30)))
            with self.assertLogs("finnhub_budget", "WARNING"):
                finnhub_budget.refused("news")
        self.assertFalse(os.path.exists(self.file))

    def test_a_file_that_cant_be_used_lets_calls_through_and_says_so_once(self):
        with patch.dict(os.environ, {"FINNHUB_BUDGET_FILE": os.path.join(self.file, "no", "such", "folder")}), \
                patch.object(finnhub_budget, "_warned", False):
            with self.assertLogs("finnhub_budget", "WARNING") as said:
                self.assertTrue(finnhub_budget.take("background"))
                self.assertTrue(finnhub_budget.take("background"))
        self.assertEqual(len(said.records), 1)

    def test_the_app_file_is_in_the_instance_folder(self):
        with patch.dict(os.environ, {}, clear=True):
            finnhub_budget.use_app_file()
            self.assertEqual(os.environ["FINNHUB_BUDGET_FILE"],
                             os.path.join(os.path.dirname(finnhub_budget.__file__), "instance", "finnhub_budget.sqlite"))

    def test_every_process_takes_the_limit_from_the_apps_env_and_nothing_else(self):
        app = os.path.dirname(self.file)
        with open(os.path.join(app, ".env"), "w") as env:
            env.write("FINNHUB_API_KEY=secret\nFINNHUB_PER_MINUTE=40\n")
        with patch.object(finnhub_budget, "FILE", finnhub_budget.Path(app, "instance", "finnhub_budget.sqlite")):
            with patch.dict(os.environ, {}, clear=True):
                finnhub_budget.use_app_file()
                self.assertEqual(os.environ["FINNHUB_PER_MINUTE"], "40")
                self.assertNotIn("FINNHUB_API_KEY", os.environ)
                self.assertEqual(finnhub_budget.lines()["background"], 25)
            with patch.dict(os.environ, {"FINNHUB_PER_MINUTE": "50"}, clear=True):
                finnhub_budget.use_app_file()
                self.assertEqual(os.environ["FINNHUB_PER_MINUTE"], "50")

    def test_processes_share_one_budget(self):
        with patch.dict(os.environ, {"FINNHUB_PER_MINUTE": "12"}), \
                ProcessPoolExecutor(3, mp_context=get_context("spawn")) as pool:
            taken = sum(pool.map(take_many, [10, 10, 10]))
        self.assertEqual(taken, 12)


class CallersTest(unittest.TestCase):
    def test_a_full_budget_stops_a_quote_before_finnhub_is_asked(self):
        with patch.object(finnhub_budget, "take", return_value=False) as take, \
                patch.object(finnhub_api.requests, "get") as get:
            with self.assertRaises(finnhub_api.BudgetFull), finnhub_budget.calls_as("background"):
                finnhub_api.get_quote("AAPL", "key")
        get.assert_not_called()
        take.assert_called_once_with("background")

    def test_an_unmarked_quote_counts_as_trading_and_never_waits(self):
        with patch.object(finnhub_budget, "take", return_value=False) as take, \
                patch.object(finnhub_api.requests, "get"):
            with self.assertRaises(finnhub_api.BudgetFull):
                finnhub_api.get_quote("AAPL", "key")
        take.assert_called_once_with("trading")

    def test_a_429_fills_the_budget(self):
        answer = requests.Response()
        answer.status_code = 429
        with patch.object(finnhub_budget, "take", return_value=True), \
                patch.object(finnhub_budget, "refused") as refused, \
                patch.object(finnhub_api.requests, "get", return_value=answer):
            with self.assertRaisesRegex(finnhub_api.FinnhubError, "rate limit"):
                finnhub_api.get_quote("AAPL", "key")
        refused.assert_called_once_with("trading")

    def test_a_full_budget_stops_finnhub_news_and_no_other_feed(self):
        with patch.object(finnhub_budget, "take", return_value=False), \
                patch.object(news.requests, "get") as get:
            with self.assertRaisesRegex(news.NewsError, "budget"):
                news.fetch_feed("finnhub", "https://finnhub.io/api/v1/news?category=general&token=key")
            get.assert_not_called()
            get.return_value.__enter__.return_value.status_code = 200
            get.return_value.__enter__.return_value.iter_content.return_value = [b"<rss></rss>"]
            self.assertEqual(news.fetch_feed("yahoo-finance"), b"<rss></rss>")

    def test_the_sampler_stops_quietly_and_starts_next_time_where_it_stopped(self):
        app, asked = Flask(__name__), []

        def quote(ticker):
            asked.append((ticker, finnhub_budget.current()))
            if ticker == "C":
                raise finnhub_api.BudgetFull("full")

        with patch("services.list_watched_tickers", return_value=["A", "B", "C", "D"]), \
                patch("services.fetch_and_store_quote", side_effect=quote), \
                patch.object(quote_sampler, "_next_ticker_index", 0):
            with self.assertNoLogs(app.logger, "WARNING"):
                quote_sampler.sample_watched_tickers(app)
            self.assertEqual(asked, [("A", "background"), ("B", "background"), ("C", "background")])
            self.assertEqual(quote_sampler._next_ticker_index, 2)
        self.assertEqual(finnhub_budget.current(), "trading")


if __name__ == "__main__":
    unittest.main()
