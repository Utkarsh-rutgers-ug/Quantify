"""Background collection of Finnhub quotes for every watched symbol."""
import os
from datetime import datetime, timezone
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler

_next_ticker_index = 0


def sample_watched_tickers(app):
    import finnhub_budget
    import services
    from models import db
    from finnhub_api import BudgetFull, FinnhubError

    global _next_ticker_index
    with app.app_context():
        tickers = services.list_watched_tickers()
        if not tickers:
            return

        # Bound each cycle and rotate fairly through larger watchlists.
        max_per_cycle = max(1, int(os.getenv("QUOTE_SAMPLE_MAX_PER_CYCLE", "25")))
        count = min(len(tickers), max_per_cycle)
        start = _next_ticker_index
        selected = [
            tickers[(start + offset) % len(tickers)]
            for offset in range(count)
        ]
        _next_ticker_index = (start + count) % len(tickers)

        for offset, ticker in enumerate(selected):
            try:
                with finnhub_budget.calls_as("background"):
                    services.fetch_and_store_quote(ticker)
            except BudgetFull:
                # Trading and news need the rest of this minute; the next cycle starts from this symbol.
                _next_ticker_index = (start + offset) % len(tickers)
                break
            except FinnhubError as exc:
                db.session.rollback()
                app.logger.warning("Could not sample %s: %s", ticker, exc)
            except Exception:
                db.session.rollback()
                app.logger.error("Sampling failed for a watched symbol; database transaction rolled back")


def _build_scheduler(app, scheduler_class):
    """Configure a scheduler without deciding how its process stays alive."""
    interval_seconds = max(5, int(os.getenv("QUOTE_SAMPLE_INTERVAL_SECONDS", "30")))
    app.config["QUANTITATOR_LIVE"] = True
    scheduler = scheduler_class(timezone="UTC")
    scheduler.add_job(
        sample_watched_tickers, "interval", seconds=interval_seconds, args=[app],
        id="quote_sampler", replace_existing=True, max_instances=1, coalesce=True,
    )
    from market_assistant import run_briefing
    scheduler.add_job(
        run_briefing, "interval", minutes=5, args=[app],
        id="market_briefing", replace_existing=True, max_instances=1,
        coalesce=True, misfire_grace_time=3600,
        next_run_time=datetime.now(timezone.utc),
    )
    return scheduler, interval_seconds


def _log_sampler_started(app, interval_seconds):
    app.logger.info(
        "Automatic Finnhub sampler started: every %s seconds", interval_seconds
    )


def start_quote_sampler(app):
    """Start sampling in the background while another local process stays alive."""
    scheduler, interval_seconds = _build_scheduler(app, BackgroundScheduler)
    scheduler.start()
    _log_sampler_started(app, interval_seconds)
    return scheduler


def run_quote_sampler_worker(app):
    """Run the sampler as the foreground process for a dedicated worker."""
    scheduler, interval_seconds = _build_scheduler(app, BlockingScheduler)
    _log_sampler_started(app, interval_seconds)
    scheduler.start()
