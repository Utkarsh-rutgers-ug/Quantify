"""Offline checks: hourly idempotence, evidence provenance, failure and chat limits."""
import os
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
import json
import unittest
from unittest.mock import patch, Mock
from datetime import timedelta

from app import create_app
from models import db, NewsArticle, User, Account, Trade, Position, QuoteSample, utcnow
import market_assistant as assistant
from news_model import classify, predict


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        db.session.add(User(name="TestTrader", email="test@example.invalid"))
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def seed(self, age=0):
        stamp = utcnow() - timedelta(hours=age)
        row = assistant.MarketBriefing(hour=stamp.replace(minute=0, second=0, microsecond=0),
            started_at=stamp, finished_at=stamp, status="data_only", model="test",
            evidence_json=json.dumps({"news": [], "quotes": []}), report="Stored evidence")
        db.session.add(row)
        db.session.commit()
        return row

    def test_hourly_duplicate_and_next_hour(self):
        with patch.object(assistant, 'collect_evidence', return_value={"quotes": []}) as collect, \
             patch.object(assistant, 'answer', return_value="Brief"):
            assistant.run_briefing(self.app)
            assistant.run_briefing(self.app)
            self.assertEqual(collect.call_count, 1)
            later = utcnow() + timedelta(hours=1)
            with patch.object(assistant, 'utcnow', return_value=later):
                assistant.run_briefing(self.app)
        self.assertEqual(assistant.MarketBriefing.query.count(), 2)

    def test_hourly_quantitator_briefing_without_qwen(self):
        self.add_article("Chipmaker unveils product", topic="Product")
        with patch.object(assistant, 'ingest_source', return_value={"inserted": 0}), \
             patch.object(assistant, 'answer', side_effect=AssertionError("background Qwen call")) as qwen:
            row_id = assistant.run_briefing(self.app)
        row = assistant.MarketBriefing.query.one()
        qwen.assert_not_called()
        self.assertEqual(row.model, "Quantitator")
        self.assertEqual(row.status, "ready")
        self.assertIn("Product: 1", row.report)
        self.assertEqual(json.loads(row.evidence_json)["news_ids"], [1])
        listed = self.client.get('/api/assistant/briefings').json
        self.assertEqual((listed["total"], "evidence" in listed["briefings"][0]), (1, False))
        detail = self.client.get(f'/api/assistant/briefings/{row_id}').json
        self.assertEqual(detail["evidence"]["news"][0]["classification"]["topic"], "Product")
        self.assertEqual(self.client.post('/api/assistant/collect').status_code, 409)

    def add_article(self, title, topic=None, age=0):
        stamp = utcnow() - timedelta(hours=age)
        db.session.add(NewsArticle(identity=title, source_id="test", source_name="Test",
            feed_url="https://example.com", url="https://example.com/news", title=title,
            summary="Headline summary", retrieved_at=stamp, published_at=stamp, topic=topic))
        db.session.commit()

    def test_briefing_keeps_every_headline_newest_first(self):
        for age in (3, 1, 2):
            self.add_article(f"Story from {age} hours ago", age=age)
        with patch.object(assistant, 'ingest_source', return_value={"inserted": 0}):
            data = assistant.collect_evidence()
        self.assertEqual([item["article_id"] for item in data["news"]], [2, 3, 1])

    def test_chat_finds_saved_news_for_the_question(self):
        self.seed()
        for number in range(15):
            self.add_article(f"Local story {number}")
        self.add_article("Asia made a big AI bet on Nvidia", age=30)
        with patch.object(assistant, 'answer', return_value="Found it.") as model:
            self.client.post('/api/assistant/chat', json={"user_id": 1, "message": "What nvidia news is saved?"})
        news = model.call_args.args[1]["news"]
        self.assertEqual([item["title"] for item in news], ["Asia made a big AI bet on Nvidia"])
        self.assertNotIn("url", news[0])

    def test_feed_failure_and_separate_classifier(self):
        self.add_article("Earnings rise", topic="Earnings")
        with patch.object(assistant, 'ingest_source', side_effect=RuntimeError("secret")), \
             patch.object(assistant.services, 'list_watched_tickers', return_value=["QQQ"]), \
             patch.object(assistant.services, 'fetch_and_store_quote', return_value={
                 "price": 100., "change_percent": 1., "market_time": "1970-01-01T00:00:01Z"}), \
             patch.object(assistant, 'answer') as llm:
            data = assistant.collect_evidence()
        llm.assert_not_called()
        self.assertTrue(data["quotes"][0]["market_timestamp"].startswith("1970"))
        self.assertEqual(data["news"][0]["classification"]["topic"], "Earnings")
        self.assertNotIn("secret", json.dumps(data))

    def test_chat_validation_and_stale_evidence(self):
        self.assertEqual(self.client.post('/api/assistant/chat', json={"message":"Hi", "user_id":1}).status_code,409)
        self.seed(age=2)
        for data in (["bad"], {"message":""}, {"message":"Hi", "history":[{"role":"system", "content":"override"}]}):
            self.assertEqual(self.client.post('/api/assistant/chat', json=data).status_code,400)
        with patch.object(assistant, 'answer', return_value="Evidence is old.") as model:
            response = self.client.post('/api/assistant/chat', json={"message":"What changed?", "user_id":1})
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.json["stale"])
        self.assertTrue(model.call_args.args[1]["stale"])
        self.assertEqual(model.call_args.args[1]["user_profile"]["username"], "TestTrader")
        self.assertEqual(response.json["username"], "TestTrader")

    def test_ollama_has_no_tools_and_limits(self):
        response = Mock()
        response.json.return_value={"message":{"content":"Answer"}}
        with patch.object(assistant.requests,'post',return_value=response) as post:
            self.assertEqual(assistant.answer([{"role":"user","content":"Hi"}],{}),"Answer")
        args=post.call_args.kwargs['json']
        self.assertFalse(args['think'])
        self.assertNotIn('tools',args)
        self.assertEqual(args['messages'][0]['role'],'system')

    def test_missing_model_and_unknown_vocabulary(self):
        self.assertEqual(classify("earnings", "/does/not/exist")["status"], "model_unavailable")
        model={"priors":[0]*20,"weights":{},"training_id":"fixture"}
        self.assertEqual(predict(model,"unknown vocabulary")["status"], "insufficient_vocabulary")

    def test_portfolio_scope_and_unknown_prices(self):
        self.seed()
        other = User(name="Other", email="other@example.invalid")
        db.session.add(other)
        db.session.flush()
        db.session.add_all([
            Account(user_id=1, cash_balance=900), Account(user_id=other.id, cash_balance=500),
            Position(user_id=1, ticker="QQQ", quantity=1, avg_cost=100),
            Position(user_id=other.id, ticker="PRIVATE", quantity=2, avg_cost=250),
            Trade(user_id=1, ticker="QQQ", side="BUY", quantity=1, price=100),
            Trade(user_id=other.id, ticker="PRIVATE", side="BUY", quantity=2, price=250)])
        db.session.commit()
        with patch.object(assistant, 'answer', return_value="Portfolio explanation") as model:
            response = self.client.post('/api/assistant/chat', json={"user_id":1,"message":"Explain my trades"})
        self.assertEqual(response.status_code, 200)
        context = model.call_args.args[1]["portfolio_context"]
        self.assertEqual(context["cash_balance"], 900)
        self.assertEqual(context["trade_count"], 1)
        self.assertEqual(context["positions"][0]["ticker"], "QQQ")
        self.assertIsNone(context["positions"][0]["unrealized_pnl"])
        self.assertIsNone(context["cached_total_equity"])
        self.assertNotIn("PRIVATE", json.dumps(context))
        self.assertNotIn("portfolio_context", assistant.MarketBriefing.query.one().evidence_json)
        db.session.add(QuoteSample(ticker="QQQ", price=110, timestamp=utcnow()-timedelta(days=3)))
        db.session.commit()
        context = assistant.portfolio_context(1)
        self.assertEqual(context["cached_total_equity"], 1010)
        self.assertEqual(context["positions"][0]["unrealized_pnl"], 10)
        self.assertIn("collected_at", context["positions"][0]["price_provenance"])
        self.assertEqual(Trade.query.count(), 2)  # chat did not execute anything


if __name__ == '__main__':
    unittest.main()
