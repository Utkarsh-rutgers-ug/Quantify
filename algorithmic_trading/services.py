"""
services.py
Business logic for the paper-trading simulation:
  - account creation / virtual cash
  - executing BUY/SELL trades against that cash balance (no real money, ever)
  - keeping Position rows in sync
  - equity curve + performance summary
  - wiring price history into risk_engine for per-position risk/signal output
"""
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional
import math
import os
from heapq import merge
from itertools import groupby
import re
from threading import Lock
import click
import pandas as pd
from flask import current_app
from sqlalchemy import case, func, insert, literal, select, text, update

from models import (
    db, User, Account, Trade, Position, Price, QuoteSample, WatchedTicker,
    STARTING_BALANCE, utcnow, iso,
)
from finnhub_api import get_quote, search_symbols, FinnhubError
from yahoo_api import hourly_bars, YahooError
import risk_engine

RANGES = {"24h": timedelta(hours=24), "1w": timedelta(days=7), "1m": timedelta(days=30),
          "1y": timedelta(days=365), "all": None}
MAX_POINTS = 1500  # more than this cannot be told apart on a screen
QUOTE_MAX_AGE = timedelta(minutes=1)
BACKFILL_START = datetime(2026, 6, 1)
TRADE_LOCK = Lock()
# When a sample's price was the price: the provider's time, or the collection time on rows without one.
SAMPLE_TIME = func.coalesce(QuoteSample.market_time, QuoteSample.timestamp)


def clean_ticker(ticker) -> str:
    if not isinstance(ticker, str):
        raise ValueError("ticker must be a symbol string")
    ticker = ticker.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", ticker):
        raise ValueError("ticker must be 1–10 letters, digits, dots, or hyphens, starting with a letter")
    return ticker


def parse_time(value: str) -> datetime:
    """Read ISO-8601 or epoch milliseconds into naive UTC. No zone means UTC."""
    try:
        if re.fullmatch(r"-?\d+", value):
            stamp = datetime.fromtimestamp(int(value) / 1000, timezone.utc)
        else:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
    except (ValueError, OverflowError, OSError):
        raise ValueError("Times must be ISO-8601 (2026-11-21T14:30:00Z) or epoch milliseconds") from None


def thin(rows):
    """Cut (time, value, ...) rows sorted by time down to about MAX_POINTS.

    Time is split into equal slices and each slice keeps its lowest and its
    highest row, so spikes survive and every row kept is a stored one.
    """
    if len(rows) <= MAX_POINTS:
        return rows
    first = rows[0][0]
    width = max((rows[-1][0] - first) / (MAX_POINTS // 2), timedelta(microseconds=1))
    kept = []
    for _, piece in groupby(rows, key=lambda row: int((row[0] - first) / width)):
        piece = list(piece)
        low, high = min(piece, key=lambda row: row[1]), max(piece, key=lambda row: row[1])
        kept.extend(row for row in piece if row is low or row is high)
    if kept[0] is not rows[0]:
        kept.insert(0, rows[0])
    if kept[-1] is not rows[-1]:
        kept.append(rows[-1])
    return kept


# ---------------------------------------------------------------------------
# Account / user setup
# ---------------------------------------------------------------------------

def create_user_with_account(name: str, email: str, starting_balance: float = STARTING_BALANCE) -> User:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("Name must contain 1–80 characters")
    if not isinstance(email, str) or len(email.strip()) > 120 or not re.fullmatch(r"[^@\s]+@[^@\s]+", email.strip()):
        raise ValueError("Email must look like name@example.com and contain at most 120 characters")
    if isinstance(starting_balance, bool):
        raise ValueError("Starting balance must be a finite positive number")
    try:
        starting_balance = float(starting_balance)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Starting balance must be a finite positive number") from None
    if not math.isfinite(starting_balance) or not 0 < starting_balance <= 1_000_000_000:
        raise ValueError("Starting balance must be a positive number up to 1,000,000,000")
    name, email = name.strip(), email.strip().lower()
    user = User(name=name, email=email)
    db.session.add(user)
    db.session.flush()  # assign user.id without committing yet

    account = Account(user_id=user.id, cash_balance=starting_balance)
    db.session.add(account)
    db.session.commit()
    return user


def get_account(user_id: int) -> Account:
    account = Account.query.filter_by(user_id=user_id).one_or_none()
    if account is None:
        raise ValueError(f"No account found for user_id={user_id}")
    return account


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------

def newest_sample(ticker: str) -> Optional[QuoteSample]:
    return (
        QuoteSample.query.filter_by(ticker=ticker)
        .order_by(QuoteSample.timestamp.desc(), QuoteSample.id.desc())
        .first()
    )


def latest_close(ticker: str) -> Optional[float]:
    sample = newest_sample(ticker.upper())
    return float(sample.price) if sample else None


def list_watched_tickers() -> List[str]:
    return [row.ticker for row in WatchedTicker.query.order_by(WatchedTicker.ticker).all()]


def watchlist() -> List[Dict]:
    """Every watched symbol with what is stored for it: samples and hourly bars."""
    stored = {}
    for model, stamp in ((QuoteSample, SAMPLE_TIME), (Price, Price.timestamp)):
        stored[model] = {ticker: rest for ticker, *rest in db.session.query(
            model.ticker, func.count(), func.min(stamp), func.max(stamp)
        ).group_by(model.ticker)}
    result = []
    for row in WatchedTicker.query.order_by(WatchedTicker.ticker).all():
        samples, first_sample, last_sample = stored[QuoteSample].get(row.ticker, (0, None, None))
        bars, first_bar, last_bar = stored[Price].get(row.ticker, (0, None, None))
        result.append({
            "ticker": row.ticker,
            "created_at": iso(row.created_at),
            "last_sampled_at": iso(row.last_sampled_at),
            "samples": samples,
            "first_sample_at": iso(first_sample),
            "last_sample_at": iso(last_sample),
            "bars": bars,
            "first_bar_at": iso(first_bar),
            "last_bar_at": iso(last_bar),
        })
    return result


def watch(ticker: str) -> None:
    """Start collecting a symbol. Finnhub must be able to price it, which keeps typos out."""
    ticker = clean_ticker(ticker)
    fetch_and_store_quote(ticker)
    if WatchedTicker.query.filter_by(ticker=ticker).first() is None:
        db.session.add(WatchedTicker(ticker=ticker, last_sampled_at=utcnow()))
        db.session.commit()


def unwatch(ticker: str) -> bool:
    """Stop collecting a symbol. Its stored samples and bars stay."""
    removed = WatchedTicker.query.filter_by(ticker=ticker.strip().upper()).delete()
    db.session.commit()
    return bool(removed)


def quote_dict(sample: QuoteSample) -> Dict:
    previous = sample.previous_close
    change = sample.price - previous if previous else 0.0
    return {
        "ticker": sample.ticker,
        "price": sample.price,
        "open": sample.open,
        "high": sample.high,
        "low": sample.low,
        "previous_close": previous,
        "change": round(change, 4),
        "change_percent": round(change / previous * 100, 4) if previous else 0.0,
        "fetched_at": iso(sample.timestamp),
        "market_time": iso(sample.market_time),
        "age_seconds": int((utcnow() - (sample.market_time or sample.timestamp)).total_seconds()),
    }


def fetch_and_store_quote(ticker: str) -> Dict:
    """Ask Finnhub for a quote. A row is stored only when the quote has moved."""
    quote = get_quote(ticker, current_app.config.get("FINNHUB_API_KEY", ""))
    market_time = (
        datetime.fromtimestamp(quote.provider_timestamp, timezone.utc).replace(tzinfo=None)
        if quote.provider_timestamp > 0
        else None
    )
    sample = newest_sample(ticker)
    watched = WatchedTicker.query.filter_by(ticker=ticker).one_or_none()
    if sample is None or sample.price != quote.price or sample.market_time != market_time:
        # The quote that just ended was last seen at the previous collection. Storing that
        # moment keeps the first and last row of every unchanged stretch, as compact-quotes does.
        if sample is not None and watched is not None and (watched.last_sampled_at or sample.timestamp) > sample.timestamp:
            db.session.add(QuoteSample(
                ticker=ticker, timestamp=watched.last_sampled_at, price=sample.price, open=sample.open,
                high=sample.high, low=sample.low, previous_close=sample.previous_close,
                market_time=sample.market_time,
            ))
        sample = QuoteSample(
            ticker=ticker,
            timestamp=quote.fetched_at,
            price=quote.price,
            open=quote.open,
            high=quote.high,
            low=quote.low,
            previous_close=quote.previous_close,
            market_time=market_time,
        )
        db.session.add(sample)
    if watched is not None:
        watched.last_sampled_at = quote.fetched_at
    db.session.commit()
    return quote_dict(sample)


def latest_quote(ticker: str) -> Optional[Dict]:
    sample = newest_sample(ticker)
    return quote_dict(sample) if sample else None


def search_market_symbols(query: str) -> List[Dict]:
    token = current_app.config.get("FINNHUB_API_KEY", "")
    return search_symbols(query, token)


def price_points(ticker: str, start: Optional[datetime] = None, end: Optional[datetime] = None) -> list:
    """Stored samples and hourly bars for one ticker on one time axis, oldest first.

    Rows are (timestamp, close, open, high, low, previous_close, source, fetched_at).
    A sample sits at the time its price is from, which on a closed market is
    earlier than fetched_at, the time it was collected. Its open/high/low are
    the provider's values for that whole day so far; a bar's are for its own hour.
    """
    samples = select(
        SAMPLE_TIME.label("timestamp"), QuoteSample.price.label("close"), QuoteSample.open,
        QuoteSample.high, QuoteSample.low, QuoteSample.previous_close,
        literal("sampled").label("source"), QuoteSample.timestamp.label("fetched_at"),
    ).where(QuoteSample.ticker == ticker)
    bars = select(
        Price.timestamp, Price.close, Price.open, Price.high, Price.low,
        literal(None), literal("hourly bar"), literal(None),
    ).where(Price.ticker == ticker)
    if start is not None:
        samples, bars = samples.where(SAMPLE_TIME >= start), bars.where(Price.timestamp >= start)
    if end is not None:
        samples, bars = samples.where(SAMPLE_TIME <= end), bars.where(Price.timestamp <= end)
    return db.session.execute(samples.union_all(bars).order_by("timestamp")).all()


def get_quote_chart(ticker: str, range_name: str,
                    start: Optional[datetime] = None, end: Optional[datetime] = None) -> Dict:
    """Stored prices for a window: a named range ending at the ticker's newest
    stored point, or an explicit start/end. Raw unless the window is too dense."""
    if range_name not in RANGES:
        raise ValueError("range must be one of: 24h, 1w, 1m, 1y, all")
    ticker = clean_ticker(ticker)
    (samples, first_sample, last_sample), (bars, first_bar, last_bar) = (
        db.session.query(func.count(), func.min(stamp), func.max(stamp))
        .filter(model.ticker == ticker).one()
        for model, stamp in ((QuoteSample, SAMPLE_TIME), (Price, Price.timestamp))
    )
    first = min(filter(None, (first_sample, first_bar)), default=None)
    last = max(filter(None, (last_sample, last_bar)), default=None)
    named = start is None and end is None
    if named and last is not None:
        end = last
        start = last - RANGES[range_name] if RANGES[range_name] else first
    rows = price_points(ticker, start, end)
    points = thin(rows)
    return {
        "ticker": ticker,
        "range": range_name if named else None,
        "start": iso(start),
        "end": iso(end),
        "first_at": iso(first),
        "last_at": iso(last),
        "sample_count": samples,
        "bar_count": bars,
        "raw_points": len(rows),
        "thinned": len(points) < len(rows),
        "points": [
            {"timestamp": iso(stamp), "close": close, "open": opened, "high": high, "low": low,
             "previous_close": previous, "source": source, "fetched_at": iso(fetched)}
            for stamp, close, opened, high, low, previous, source, fetched in points
        ],
    }


def backfill_prices() -> List[Dict]:
    """Download hourly bars for every watched ticker, from where its stored bars
    stop (or its first sample, or June 2026) up to now."""
    now = utcnow()
    report = []
    for ticker in list_watched_tickers():
        newest_bar = db.session.query(func.max(Price.timestamp)).filter(Price.ticker == ticker).scalar()
        first_sample = db.session.query(func.min(QuoteSample.timestamp)).filter(QuoteSample.ticker == ticker).scalar()
        start = newest_bar or (first_sample or BACKFILL_START).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            bars = hourly_bars(ticker, start, now)
        except YahooError as exc:
            report.append({"ticker": ticker, "added": 0, "error": str(exc)})
            continue
        known = {stamp for (stamp,) in db.session.query(Price.timestamp).filter(
            Price.ticker == ticker, Price.timestamp >= start)}
        new = [dict(bar, ticker=ticker) for bar in bars if bar["timestamp"] not in known]
        if new:
            db.session.execute(insert(Price), new)
            db.session.commit()
        report.append({"ticker": ticker, "added": len(new), "error": None})
    return report


def compact_quotes() -> int:
    """Delete samples identical to both the row before and the row after them
    for the same ticker, so each run of repeats keeps its first and last row."""
    fields = "price, open, high, low, previous_close, market_time"
    before = ", ".join(f"LAG({name}) OVER run" for name in fields.split(", "))
    after = before.replace("LAG", "LEAD")
    removed = db.session.execute(text(f"""
        DELETE FROM quote_samples WHERE id IN (
            SELECT id FROM (
                SELECT id, ({fields}) IS ({before}) AS repeats, ({fields}) IS ({after}) AS repeated
                FROM quote_samples
                WINDOW run AS (PARTITION BY ticker ORDER BY timestamp, id))
            WHERE repeats AND repeated)""")).rowcount
    db.session.commit()
    return removed


# ---------------------------------------------------------------------------
# Paper trading: this is the core of the simulation.
# Every trade moves virtual cash in Account and updates Position.
# No real brokerage, no real money, ever.
# ---------------------------------------------------------------------------

def submit_trade(
    user_id: int,
    ticker: str,
    side: str,
    quantity: int,
    when: Optional[datetime] = None,
) -> Dict:
    if type(user_id) is not int or not 0 < user_id <= 2_147_483_647:
        raise ValueError("user_id must be a positive integer")
    if type(quantity) is not int or not 0 < quantity <= 2_147_483_647:
        raise ValueError("quantity must be a positive whole number within the supported range")
    ticker = clean_ticker(ticker)
    if not isinstance(side, str):
        raise ValueError("side must be BUY or SELL")
    side = side.strip().upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("side must be BUY or SELL")

    # An order placed now never fills at an old price: the provider is asked again
    # first, and if it cannot answer while the stored price is over a minute old,
    # the order is refused. A trade given its own time is a replay and is left alone.
    quote_error = None
    sample = newest_sample(ticker)
    if when is None and (sample is None or utcnow() - sample.timestamp > QUOTE_MAX_AGE):
        try:
            fetch_and_store_quote(ticker)
        except FinnhubError as exc:
            if sample is not None:
                raise
            quote_error = exc

    # One order at a time in this process; the compare-and-set below still
    # guards against another process changing the account.
    with TRADE_LOCK:
        when = when or utcnow()
        account = get_account(user_id)

        # Execution price always comes from server-held market data.
        price = latest_close(ticker)
        if price is None:
            raise quote_error
        try:
            price = float(price)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Market price must be finite and greater than zero") from None
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Market price must be finite and greater than zero")
        if not math.isfinite(price * quantity):
            raise ValueError("Trade value exceeds the supported range")
        if not math.isfinite(account.cash_balance) or not math.isfinite(account.cash_balance + price * quantity):
            raise ValueError("Account balance exceeds the supported range")
        previous_cash = account.cash_balance
        position = Position.query.filter_by(user_id=user_id, ticker=ticker).one_or_none()
        if side == "BUY" and (position.quantity if position else 0) + quantity > 2_147_483_647:
            raise ValueError("Position quantity exceeds the supported range")

        realized_pnl = None

        if side == "BUY":
            cost = price * quantity
            if cost > account.cash_balance:
                raise ValueError(
                    f"Insufficient virtual cash: trade costs {cost:.2f}, "
                    f"available balance is {account.cash_balance:.2f}"
                )
            account.cash_balance -= cost

            if position is None:
                position = Position(user_id=user_id, ticker=ticker, quantity=0, avg_cost=0.0)
                db.session.add(position)

            # weighted-average cost basis
            new_qty = position.quantity + quantity
            position.avg_cost = (
                (position.avg_cost * position.quantity) + (price * quantity)
            ) / new_qty
            position.quantity = new_qty

        else:  # SELL
            if position is None or position.quantity < quantity:
                held = position.quantity if position else 0
                raise ValueError(
                    f"Cannot sell {quantity} shares of {ticker}; only {held} held in the simulation"
                )
            proceeds = price * quantity
            realized_pnl = round((price - position.avg_cost) * quantity, 2)

            account.cash_balance += proceeds
            position.quantity -= quantity
            # avg_cost stays the same for any remaining shares; reset to 0 if fully closed
            if position.quantity == 0:
                position.avg_cost = 0.0

        trade = Trade(
            user_id=user_id,
            ticker=ticker,
            side=side,
            quantity=quantity,
            price=price,
            realized_pnl=realized_pnl,
            timestamp=when,
        )
        # Compare-and-set cash before flushing positions to reject an order whose
        # observed balance changed while it was being prepared.
        with db.session.no_autoflush:
            changed = db.session.execute(update(Account).where(
                Account.id == account.id, Account.cash_balance == previous_cash
            ).values(cash_balance=account.cash_balance).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            db.session.rollback()
            raise ValueError("Account changed during this trade. Refresh and try again.")
        db.session.expire(account, ["cash_balance"])
        db.session.add(trade)
        db.session.commit()

    sample = newest_sample(ticker)
    price_as_of = (sample.market_time or sample.timestamp) if sample else None
    return {
        "trade_id": trade.id,
        "ticker": trade.ticker,
        "side": trade.side,
        "quantity": trade.quantity,
        "price": trade.price,
        "price_as_of": iso(price_as_of),
        "price_age_seconds": int((utcnow() - price_as_of).total_seconds()) if price_as_of else None,
        "realized_pnl": realized_pnl,
        "cash_balance": round(account.cash_balance, 2),
    }


def get_positions(user_id: int) -> List[Dict]:
    """Current open positions with live valuation against cached prices."""
    rows = Position.query.filter_by(user_id=user_id).all()
    result = []
    for p in rows:
        if p.quantity == 0:
            continue
        sample = newest_sample(p.ticker)
        last_close = float(sample.price) if sample else None
        market_value = p.quantity * last_close if last_close is not None else None
        unrealized_pl = (last_close - p.avg_cost) * p.quantity if last_close is not None else None
        result.append(
            {
                "ticker": p.ticker,
                "quantity": p.quantity,
                "avg_cost": round(p.avg_cost, 4),
                "last_price": round(last_close, 4) if last_close is not None else None,
                "price_as_of": iso(sample.market_time or sample.timestamp) if sample else None,
                "market_value": round(market_value, 2) if market_value is not None else None,
                "unrealized_pl": round(unrealized_pl, 2) if unrealized_pl is not None else None,
            }
        )
    return result


def get_portfolio_summary(user_id: int) -> Dict:
    account = get_account(user_id)
    positions = get_positions(user_id)
    complete = all(p["market_value"] is not None for p in positions)
    invested_value = sum(p["market_value"] for p in positions) if complete else None
    total_equity = account.cash_balance + invested_value if complete else None
    realized = db.session.query(func.sum(Trade.realized_pnl)).filter(Trade.user_id == user_id).scalar()
    return {
        "starting_balance": initial_balance(user_id, account.cash_balance),
        "cash_balance": round(account.cash_balance, 2),
        "invested_value": round(invested_value, 2) if complete else None,
        "total_equity": round(total_equity, 2) if complete else None,
        "realized_pl": round(realized or 0, 2),
        "valuation_complete": complete,
        "positions": positions,
    }


def initial_balance(user_id, cash_balance):
    """Infer initial cash from this account's ledger without loading trade objects."""
    net_spend = db.session.query(func.sum(case(
        (Trade.side == "BUY", Trade.price * Trade.quantity),
        else_=-Trade.price * Trade.quantity))).filter(Trade.user_id == user_id).scalar() or 0
    return round(cash_balance + net_spend, 2)


# ---------------------------------------------------------------------------
# Equity curve / performance (uses realized + unrealized trade history)
# ---------------------------------------------------------------------------

def build_equity_curve(user_id: int, start: Optional[datetime] = None) -> pd.DataFrame:
    """Replay every trade and quote sample into one combined account-equity line."""
    trades = (
        Trade.query.filter_by(user_id=user_id).order_by(Trade.timestamp.asc()).all()
    )
    account = get_account(user_id)
    if not trades:
        # Nothing has happened yet: the account has been worth its cash all along.
        cash = float(account.cash_balance)
        points = [{"timestamp": account.created_at or utcnow(), "equity": cash},
                  {"timestamp": utcnow(), "equity": cash}]
        return from_start(pd.DataFrame(points), start)

    symbols = sorted({t.ticker for t in trades})
    first_trade_at = trades[0].timestamp

    # Infer the account's original cash from its current cash and full ledger.
    # This also supports users created with a non-default starting balance.
    starting_cash = float(account.cash_balance)
    for t in trades:
        amount = float(t.price) * t.quantity
        starting_cash += amount if t.side == "BUY" else -amount

    samples = db.session.execute(
        select(QuoteSample.timestamp, QuoteSample.ticker, QuoteSample.price)
        .where(QuoteSample.ticker.in_(symbols), QuoteSample.timestamp >= first_trade_at)
        .order_by(QuoteSample.timestamp.asc())
    ).all()

    # Both queries are chronological. Merge them in linear time without building
    # and sorting a second dictionary of the entire quote history.
    changes = merge(
        ((row.timestamp, 0, row) for row in samples),
        ((row.timestamp, 1, row) for row in trades),
        key=lambda change: change[:2],
    )
    running_cash = starting_cash
    invested_value = 0.0
    quantities = {symbol: 0 for symbol in symbols}
    last_prices = {}
    points = [{"timestamp": first_trade_at - timedelta(microseconds=1), "equity": starting_cash}]
    for timestamp, updates in groupby(changes, key=lambda change: change[0]):
        # Each quote/trade is visited once. Samples precede trades at equal times.
        for _, kind, row in updates:
            price = float(row.price)
            invested_value += quantities[row.ticker] * (price - last_prices.get(row.ticker, 0.0))
            last_prices[row.ticker] = price
            if kind == 1:
                quantity = row.quantity if row.side == "BUY" else -row.quantity
                amount = price * quantity
                running_cash -= amount
                quantities[row.ticker] += quantity
                invested_value += amount
        points.append({"timestamp": timestamp, "equity": running_cash + invested_value})

    return from_start(pd.DataFrame(points), start)


def from_start(curve: pd.DataFrame, start: Optional[datetime]) -> pd.DataFrame:
    """Cut a curve to begin at `start`, carrying in the value it had by then."""
    if start is None:
        return curve
    earlier = curve[curve["timestamp"] < start]
    curve = curve[curve["timestamp"] >= start]
    if earlier.empty:
        return curve
    carried = pd.DataFrame({"timestamp": [start], "equity": [earlier["equity"].iloc[-1]]})
    return pd.concat([carried, curve], ignore_index=True)


def performance_summary(curve: pd.DataFrame) -> Dict:
    if curve.empty:
        return {"equity_start": 0, "equity_end": 0, "gain_abs": 0, "gain_pct": 0}
    start_val = float(curve["equity"].iloc[0])
    end_val = float(curve["equity"].iloc[-1])
    gain_abs = end_val - start_val
    gain_pct = (gain_abs / start_val * 100.0) if start_val != 0 else 0.0
    return {
        "equity_start": round(start_val, 2),
        "equity_end": round(end_val, 2),
        "gain_abs": round(gain_abs, 2),
        "gain_pct": round(gain_pct, 2),
    }


# ---------------------------------------------------------------------------
# Risk advisor: wires risk_engine.py into live positions for this user
# ---------------------------------------------------------------------------

def daily_bars(ticker: str) -> pd.DataFrame:
    """One close/high/low row per trading day, from stored hourly bars and samples.

    Only weekday prices stamped inside the regular New York session count, so a
    weekend repeat of Friday's quote cannot pass for a trading day.
    """
    rows = price_points(ticker)
    if not rows:
        return pd.DataFrame(columns=["close", "high", "low"])
    frame = pd.DataFrame(rows, columns=["timestamp", "close", "open", "high", "low", "previous_close", "source", "fetched_at"])
    local = frame["timestamp"].dt.tz_localize("UTC").dt.tz_convert("America/New_York")
    minute = local.dt.hour * 60 + local.dt.minute
    frame = frame.assign(day=local.dt.date, high=frame["high"].fillna(frame["close"]),
                         low=frame["low"].fillna(frame["close"]))
    frame = frame[(local.dt.weekday < 5) & (minute >= 570) & (minute <= 960)]
    daily = frame.groupby("day").agg(close=("close", "last"), high=("high", "max"), low=("low", "min"))
    daily.index = pd.to_datetime(daily.index)
    return daily


def assess_ticker_risk(ticker: str) -> Dict:
    ticker = clean_ticker(ticker)
    daily = daily_bars(ticker)
    window = daily.tail(21)
    # Friday to Tuesday over a Monday holiday is the longest gap a full history has.
    for earlier, later in zip(window.index, window.index[1:]):
        if (later - earlier).days > 4:
            raise ValueError(
                f"{ticker} has no stored prices between {earlier.date()} and {later.date()}, so its "
                "last 21 stored days are not 21 consecutive trading days. Run flask backfill-prices "
                "to fill the gap."
            )
    assessment = risk_engine.assess(daily, ticker).to_dict()
    assessment["window_start"] = str(window.index[0].date())
    assessment["observations"] = len(window)
    return assessment


def assess_portfolio_risk(user_id: int) -> Dict:
    get_account(user_id)
    assessments, unassessed = [], []
    for p in get_positions(user_id):
        try:
            assessments.append(assess_ticker_risk(p["ticker"]))
        except ValueError as exc:
            unassessed.append({"ticker": p["ticker"], "reason": str(exc)})
    result = risk_engine.assess_portfolio(assessments)
    result["unassessed"] = unassessed
    return result


def register_commands(app):
    @app.cli.command("backfill-prices")
    def backfill_command():
        """Download free hourly Yahoo bars for every watched ticker, up to now."""
        for row in backfill_prices():
            click.echo(f"{row['ticker']}: {row['error'] or str(row['added']) + ' new bars'}")
        for row in watchlist():
            click.echo(f"{row['ticker']}: {row['bars']} bars, {row['first_bar_at']} to {row['last_bar_at']}")

    @app.cli.command("compact-quotes")
    def compact_command():
        """One-off: delete repeated quote samples (first and last of each run stay), then VACUUM."""
        path = db.engine.url.database
        rows, size = QuoteSample.query.count(), os.path.getsize(path)
        removed = compact_quotes()
        with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text("VACUUM"))
        click.echo(f"quote_samples: {rows} rows before, {rows - removed} after")
        click.echo(f"{path}: {size / 1e6:.1f} MB before, {os.path.getsize(path) / 1e6:.1f} MB after")
