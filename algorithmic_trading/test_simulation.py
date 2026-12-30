"""End-to-end check of the paper-trading simulation on synthetic prices (no network)."""
import os
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["FINNHUB_API_KEY"] = "offline-test-token"

import unittest
from datetime import datetime, timedelta

from app import create_app
from models import db, Price, QuoteSample
import services


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def seed_days(self, ticker, days, skip=()):
        """One noon bar per weekday, newest last, ending on Friday 2026-11-20."""
        day, added = datetime(2026, 11, 20, 17), 0
        while added < days:
            if day.weekday() < 5:
                if added not in skip:
                    price = 150 + added % 7
                    db.session.add(Price(ticker=ticker, timestamp=day, open=price, high=price + 1,
                                         low=price - 1, close=price))
                added += 1
            day -= timedelta(days=1)
        db.session.commit()

    def test_buy_sell_and_portfolio_rollup(self):
        user = services.create_user_with_account(name="Test Trader", email="Trader@Example.com")
        self.assertEqual(user.email, "trader@example.com")
        self.assertEqual(services.get_account(user.id).cash_balance, services.STARTING_BALANCE)
        self.seed_days("AAPL", 30)
        db.session.add_all([QuoteSample(ticker="AAPL", price=150), QuoteSample(ticker="QQQ", price=600)])
        db.session.commit()

        bought = services.submit_trade(user_id=user.id, ticker="AAPL", side="BUY", quantity=50)
        self.assertEqual(bought["cash_balance"], services.STARTING_BALANCE - 7500)
        self.assertLess(bought["price_age_seconds"], 60)
        services.submit_trade(user_id=user.id, ticker="QQQ", side="BUY", quantity=1)
        sold = services.submit_trade(user_id=user.id, ticker="AAPL", side="SELL", quantity=25)
        self.assertEqual(sold["realized_pnl"], 0)
        with self.assertRaisesRegex(ValueError, "Insufficient virtual cash"):
            services.submit_trade(user_id=user.id, ticker="AAPL", side="BUY", quantity=1_000_000)

        summary = services.get_portfolio_summary(user.id)
        self.assertEqual([p["ticker"] for p in summary["positions"]], ["AAPL", "QQQ"])
        self.assertEqual(summary["total_equity"], services.STARTING_BALANCE)

        # The two quotes were stamped now so the trades had a fresh price. On a weekday during the session that also makes
        # today a trading day, so they move after a close before the risk check reads the seeded days.
        QuoteSample.query.update({QuoteSample.timestamp: datetime(2026, 11, 20, 22)})
        db.session.commit()
        risk = services.assess_portfolio_risk(user.id)
        self.assertEqual([p["ticker"] for p in risk["positions"]], ["AAPL"])
        self.assertEqual(risk["positions"][0]["observations"], 21)
        self.assertEqual([p["ticker"] for p in risk["unassessed"]], ["QQQ"])
        self.assertIn("0 of 21", risk["unassessed"][0]["reason"])

    def test_risk_refuses_days_that_are_not_consecutive(self):
        self.seed_days("AAPL", 40, skip=range(5, 15))
        with self.assertRaisesRegex(ValueError, "not 21 consecutive trading days"):
            services.assess_ticker_risk("AAPL")

    def test_weekend_samples_are_not_trading_days(self):
        saturday = datetime(2026, 11, 21, 17)
        db.session.add_all([QuoteSample(ticker="AAPL", price=150, timestamp=saturday + timedelta(minutes=i))
                            for i in range(3)])
        db.session.commit()
        self.assertTrue(services.daily_bars("AAPL").empty)


if __name__ == "__main__":
    unittest.main()
