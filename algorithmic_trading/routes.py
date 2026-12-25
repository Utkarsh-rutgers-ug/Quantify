"""
routes.py
REST API for the paper-trading simulation.
"""
from flask import Blueprint, request, current_app
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from datetime import datetime, timezone

from models import db, User, Trade, iso
from finnhub_api import FinnhubError
import services

api_bp = Blueprint("api", __name__)

# The column that says when each row was written, for the overview.
TIME_COLUMNS = {
    "users": "created_at", "accounts": "created_at", "trades": "timestamp",
    "watched_tickers": "created_at", "quote_samples": "timestamp", "prices": "timestamp",
    "news_articles": "retrieved_at", "market_briefings": "started_at",
    "news_events": "linked_at", "event_prices": "timestamp",
}


def time_range():
    """Optional start and end query parameters as naive UTC; ValueError if malformed."""
    return tuple(services.parse_time(request.args[name]) if request.args.get(name) else None
                 for name in ("start", "end"))


@api_bp.route("/news/sources", methods=["GET"])
def news_sources():
    from news import SOURCES
    from news_model import LABELS
    return {"sources": [{"id": key, "name": value["name"], "feed_url": value["url"]}
                        for key, value in SOURCES.items()],
            "topics": LABELS}


@api_bp.route("/news", methods=["GET"])
def news_articles():
    from news import SOURCES, serialize_article, mentions, symbol_pattern
    from models import NewsArticle
    from paper_replay import ALIASES
    try:
        limit = int(request.args.get("limit", "50"))
        offset = int(request.args.get("offset", "0"))
        start, end = time_range()
    except ValueError:
        return {"error": "limit and offset must be integers; start and end must be times"}, 400
    if not 1 <= limit <= 100 or offset < 0:
        return {"error": "limit must be 1–100 and offset must not be negative"}, 400
    query = NewsArticle.query
    source = request.args.get("source")
    if source:
        if source not in SOURCES:
            return {"error": "Unknown news source"}, 400
        query = query.filter_by(source_id=source)
    person = request.args.get("person")
    if person:
        if person != "jim-cramer":
            return {"error": "The initial person filter supports jim-cramer only"}, 400
        query = query.filter_by(cramer_mention=True)
    if request.args.get("topic"):
        query = query.filter_by(topic=request.args["topic"])
    if request.args.get("q"):
        for word in request.args["q"].split():
            query = query.filter(NewsArticle.title.ilike(f"%{word}%") | NewsArticle.summary.ilike(f"%{word}%"))
    if request.args.get("ticker"):
        try:
            ticker = services.clean_ticker(request.args["ticker"])
        except ValueError as e:
            return {"error": str(e)}, 400
        # Headlines name the company far more often than its symbol, so a known name matches too.
        pattern = symbol_pattern(ticker)
        if ticker in ALIASES:
            pattern += rf"|(?i:\b(?:{ALIASES[ticker]})\b)"
        query = query.filter(mentions(pattern))
    if start:
        query = query.filter(NewsArticle.published_at >= start)
    if end:
        query = query.filter(NewsArticle.published_at <= end)
    rows = query.order_by(NewsArticle.published_at.desc().nulls_last(), NewsArticle.id.desc()
                          ).offset(offset).limit(limit).all()
    return {"articles": [serialize_article(row) for row in rows], "total": query.count(), "offset": offset,
            "order": "newest published first", "coverage": "feed headlines and summaries only"}


@api_bp.route("/health", methods=["GET"])
def health():
    return {"status": "ok"}


@api_bp.route("/overview", methods=["GET"])
def overview():
    """Every table in both databases: how many rows, and from when to when."""
    from paper_replay import archive_overview
    tables = []
    for name in inspect(db.engine).get_table_names():
        column = TIME_COLUMNS.get(name)
        if column:
            rows, first, last = db.session.execute(
                text(f"SELECT COUNT(*), MIN({column}), MAX({column}) FROM {name}")).one()
            first, last = (iso(datetime.fromisoformat(str(value))) if value else None for value in (first, last))
        else:
            rows, first, last = db.session.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar(), None, None
        tables.append({"database": "trading", "table": name, "rows": rows, "first_at": first, "last_at": last})
    return {"tables": tables + archive_overview()}


@api_bp.route("/coverage", methods=["GET"])
def coverage():
    """Rows written on each UTC day, per table, newest day first. A day nothing was collected is absent."""
    days = {}
    for name in inspect(db.engine).get_table_names():
        column = TIME_COLUMNS.get(name)
        if column:
            counts = db.session.execute(text(
                f"SELECT date({column}), COUNT(*) FROM {name} WHERE {column} IS NOT NULL GROUP BY 1"))
            for day, rows in counts:
                days.setdefault(day, {})[name] = rows
    return {"days": [dict(days[day], day=day) for day in sorted(days, reverse=True)]}


# --- Users / accounts -------------------------------------------------

@api_bp.route("/users", methods=["GET"])
def list_users():
    rows = User.query.order_by(User.id.asc()).all()
    return {"users": [{"id": u.id, "name": u.name, "email": u.email, "created_at": iso(u.created_at)}
                      for u in rows]}


@api_bp.route("/users", methods=["POST"])
def create_user():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not {"name", "email"} <= data.keys():
        return {"error": "Expected a JSON object with name and email"}, 400
    starting_balance = data.get("starting_balance", services.STARTING_BALANCE)
    try:
        user = services.create_user_with_account(
            name=data["name"], email=data["email"], starting_balance=starting_balance
        )
    except ValueError as e:
        db.session.rollback()
        return {"error": str(e)}, 400
    except SQLAlchemyError:
        db.session.rollback()
        return {"error": "Could not create trader. Use a unique email and try again."}, 400
    return {"id": user.id, "name": user.name, "email": user.email}, 201


@api_bp.route("/account/<int:user_id>", methods=["GET"])
def account_summary(user_id):
    try:
        summary = services.get_portfolio_summary(user_id)
    except ValueError as e:
        return {"error": str(e)}, 404
    return summary


# --- Market data --------------------------------------------------------

@api_bp.route("/quote/<ticker>", methods=["GET", "POST"])
def quote(ticker):
    """GET reads the newest stored quote. Only POST asks Finnhub and stores the answer."""
    try:
        ticker = services.clean_ticker(ticker)
        if request.method == "POST":
            return services.fetch_and_store_quote(ticker)
    except ValueError as e:
        return {"error": str(e)}, 400
    except FinnhubError as e:
        return {"error": str(e)}, 502
    result = services.latest_quote(ticker)
    if result is None:
        return {"error": f"No stored quote for {ticker}. POST to this address to fetch one."}, 404
    return result


@api_bp.route("/quotes", methods=["GET"])
def quotes():
    """Newest stored quote for each of ?tickers=AAPL,MSFT; symbols with none are left out."""
    found = (services.latest_quote(ticker.strip().upper()) for ticker in request.args.get("tickers", "").split(",")[:50])
    return {"quotes": [q for q in found if q]}


@api_bp.route("/symbols", methods=["GET"])
def symbols():
    query = request.args.get("q", "").strip()
    if len(query) < 1:
        return {"results": []}
    try:
        return {"results": services.search_market_symbols(query)}
    except FinnhubError as e:
        return {"error": str(e)}, 502


@api_bp.route("/chart/<ticker>", methods=["GET"])
def chart(ticker):
    try:
        start, end = time_range()
        return services.get_quote_chart(ticker, request.args.get("range", "24h").lower(), start, end)
    except ValueError as e:
        return {"error": str(e)}, 400


@api_bp.route("/watchlist", methods=["GET"])
def watchlist():
    return {"watchlist": services.watchlist()}


@api_bp.route("/watchlist", methods=["POST"])
def watch():
    data = request.get_json(silent=True)
    try:
        services.watch(data.get("ticker") if isinstance(data, dict) else None)
    except ValueError as e:
        return {"error": str(e)}, 400
    except FinnhubError as e:
        return {"error": str(e)}, 502
    return {"watchlist": services.watchlist()}, 201


@api_bp.route("/watchlist/<ticker>", methods=["DELETE"])
def unwatch(ticker):
    if not services.unwatch(ticker):
        return {"error": f"{ticker.upper()} is not on the watchlist."}, 404
    return {"watchlist": services.watchlist()}


@api_bp.route("/prices/backfill", methods=["POST"])
def backfill():
    """Download the hourly bars the watchlist is missing."""
    return {"results": services.backfill_prices()}


# --- Trading (paper / simulated, virtual cash only) ---------------------

@api_bp.route("/trades", methods=["POST"])
def create_trade():
    data = request.get_json(silent=True)
    required = {"user_id", "ticker", "side", "quantity"}
    if not isinstance(data, dict) or not required <= data.keys():
        return {"error": "Expected a JSON object with user_id, ticker, side, and quantity"}, 400
    if "price" in data:
        return {"error": "Execution price is determined by the server; omit price"}, 400
    if data.keys() - required:
        return {"error": "Unsupported trade fields"}, 400
    try:
        res = services.submit_trade(
            user_id=data["user_id"],
            ticker=data["ticker"],
            side=data["side"],
            quantity=data["quantity"],
        )
    except FinnhubError as e:
        db.session.rollback()
        return {"error": str(e)}, 502
    except ValueError as e:
        db.session.rollback()
        return {"error": str(e)}, 400
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.error("Trade could not be saved due to a database error")
        return {"error": "Trade could not be saved. Please try again later."}, 503
    return res


@api_bp.route("/trades", methods=["GET"])
def list_trades():
    user_id = request.args.get("user_id", type=int)
    if user_id is None or user_id <= 0:
        return {"error": "A positive user_id is required"}, 400
    q = Trade.query.filter_by(user_id=user_id)
    rows = q.order_by(Trade.timestamp.asc()).all()
    return {
        "trades": [
            {
                "id": t.id,
                "user_id": t.user_id,
                "ticker": t.ticker,
                "side": t.side,
                "quantity": t.quantity,
                "price": t.price,
                "realized_pnl": t.realized_pnl,
                "timestamp": iso(t.timestamp),
            }
            for t in rows
        ]
    }


@api_bp.route("/positions", methods=["GET"])
def positions():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return {"error": "user_id is required"}, 400
    try:
        services.get_account(user_id)
    except ValueError as e:
        return {"error": str(e)}, 404
    return {"positions": services.get_positions(user_id)}


@api_bp.route("/performance", methods=["GET"])
def get_performance():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return {"error": "user_id is required"}, 400
    try:
        start, end = time_range()
    except ValueError as e:
        return {"error": str(e)}, 400
    try:
        curve = services.build_equity_curve(user_id, start=start)
    except ValueError as e:
        return {"error": str(e)}, 404
    if end is not None:
        curve = curve[curve["timestamp"] <= end]
    rows = [(stamp.to_pydatetime(), float(equity)) for stamp, equity in zip(curve["timestamp"], curve["equity"])]
    return {
        "curve": [{"timestamp": iso(stamp), "equity": round(equity, 2)} for stamp, equity in services.thin(rows)],
        "raw_points": len(rows),
        "summary": services.performance_summary(curve),
    }


# --- Risk advisor (local, rule-based, no external AI calls) -------------

@api_bp.route("/risk/<ticker>", methods=["GET"])
def risk_for_ticker(ticker):
    try:
        ticker = services.clean_ticker(ticker)
    except ValueError as e:
        return {"error": str(e)}, 400
    try:
        return services.assess_ticker_risk(ticker)
    except ValueError as e:
        return {"error": str(e)}, 404


@api_bp.route("/risk/portfolio", methods=["GET"])
def risk_for_portfolio():
    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return {"error": "user_id is required"}, 400
    try:
        return services.assess_portfolio_risk(user_id)
    except ValueError as e:
        return {"error": str(e)}, 404


# --- News as stories, and the market clock (read-only) ------------------------------

def ledger_reads(mode, keys):
    """A Quantitator ledger's reads of these articles, by article key; empty when the ledger isn't there."""
    from contextlib import closing
    from paper_replay import DB, news_tables, read_only, utc_text
    reads = {}
    if not mode or not keys or not DB.exists():
        return reads
    keys = [str(k) for k in keys]
    with closing(read_only()) as c:
        if not news_tables(c):
            return reads
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            for r in c.execute(f"select * from judgment where mode = ? and article in ({','.join('?' * len(chunk))})",
                               [mode] + chunk):
                key = int(r["article"]) if r["article"].isdigit() else r["article"]
                reads.setdefault(key, []).append({
                    "ticker": r["ticker"], "direction": r["direction"], "strength": r["strength"],
                    "lasting": bool(r["lasting"]), "acted": bool(r["acted"]), "outcome": r["outcome"],
                    "published": utc_text(r["published"]), "judged": utc_text(r["judged"])})
    return reads


def read_articles(mode, filters, before, wanted):
    """The articles a ledger read, newest first by the ledger's own clock, with those times, and whether the
    ledger has more. Live ledgers key a read by the app's article id; the test ledgers read the replay archive
    (keyed by link) and saved copies of the app's feed ("saved-<id>"). A read with no stored article stands in
    for it with its own headline."""
    from contextlib import closing
    from models import NewsArticle
    from news import serialize_article
    from paper_replay import DB, news_tables, read_only, utc_text
    if not mode or not DB.exists():
        return [], [], False
    tests = [("mode = ?", mode)] + [(f"{column} = ?", filters[name]) for name, column in
                                    (("ticker", "ticker"), ("direction", "direction"), ("topic", "topic")) if filters[name]]
    tests += [("title like ?", f"%{word}%") for word in filters["q"].split()]
    if before:
        tests.append(("published < ?", before.replace(tzinfo=timezone.utc).timestamp()))
    with closing(read_only()) as c:
        if not news_tables(c):
            return [], [], False
        rows = c.execute(f"select article, title, source, topic, published, judged from judgment "
                         f"where {' and '.join(t for t, _ in tests)} order by published desc limit ?",
                         [v for _, v in tests] + [wanted]).fetchall()
    stored_id = lambda key: int(key) if key.isdigit() else int(key[6:]) if key.startswith("saved-") and key[6:].isdigit() else None
    ids = {stored_id(r["article"]) for r in rows} - {None}
    stored = {a.id: serialize_article(a) for a in NewsArticle.query.filter(NewsArticle.id.in_(ids))} if ids else {}
    articles, times, seen = [], [], set()
    for r in rows:
        key = int(r["article"]) if r["article"].isdigit() else r["article"]
        if key in seen:
            continue
        seen.add(key)
        found = stored.get(stored_id(r["article"]))
        articles.append(dict(found, id=key) if found else {
            "id": key, "title": r["title"], "source": r["source"], "summary": "", "topic": r["topic"],
            "url": key if str(key).startswith("http") else None,
            "published_at": utc_text(r["published"]), "retrieved_at": utc_text(r["judged"])})
        times.append(utc_text(r["published"]))  # the ledger's clock, which the query pages on
    return articles, times, len(rows) == wanted


@api_bp.route("/news/stories", methods=["GET"])
def news_stories():
    """Headlines grouped into stories, newest first, each with how a Quantitator ledger read it.
    Filters: q, ticker, topic, scope (market, the default: wire services and market sites; or all), before (the
    last page's next_before) and limit (stories, 1-60). read=1 keeps only stories the ledger read; then ticker and
    direction pick among its reads. mode picks the ledger, the live one by default."""
    from models import NewsArticle
    from news import serialize_article, mentions, symbol_pattern
    from news_view import group, page, raw_names
    from paper_replay import ALIASES
    try:
        limit = int(request.args.get("limit", "30"))
        before = services.parse_time(request.args["before"]) if request.args.get("before") else None
    except ValueError:
        return {"error": "limit must be an integer and before a time"}, 400
    try:
        ticker = services.clean_ticker(request.args["ticker"]) if request.args.get("ticker") else None
    except ValueError as e:
        return {"error": str(e)}, 400
    scope, direction = request.args.get("scope", "market"), request.args.get("direction") or None
    if not 1 <= limit <= 60 or scope not in ("market", "all") or direction not in (None, "positive", "negative", "neutral"):
        return {"error": "limit must be 1–60, scope market or all, and direction positive, negative or neutral"}, 400
    try:
        from quantitator import LIVE
    except ImportError:
        LIVE = None
    mode = request.args.get("mode") or LIVE
    wanted = limit * 6 + 40    # copies outnumber stories, so read more rows than stories
    words = request.args.get("q", "")

    if request.args.get("read") == "1":
        articles, times, full = read_articles(
            mode, {"ticker": ticker, "direction": direction, "topic": request.args.get("topic"), "q": words}, before, wanted)
    else:
        query = NewsArticle.query
        if scope == "market":
            query = query.filter(NewsArticle.source_name.in_(raw_names()))
        if request.args.get("topic"):
            query = query.filter_by(topic=request.args["topic"])
        for word in words.split():
            query = query.filter(NewsArticle.title.ilike(f"%{word}%") | NewsArticle.summary.ilike(f"%{word}%"))
        if ticker:
            pattern = symbol_pattern(ticker) + (rf"|(?i:\b(?:{ALIASES[ticker]})\b)" if ticker in ALIASES else "")
            query = query.filter(mentions(pattern))
        if before:
            query = query.filter(NewsArticle.published_at < before)
        rows = query.order_by(NewsArticle.published_at.desc().nulls_last(), NewsArticle.id.desc()).limit(wanted).all()
        articles, full = [serialize_article(row) for row in rows], len(rows) == wanted
        times = [a["published_at"] for a in articles]

    shown, next_before = page(articles, times, limit, full)
    reads = ledger_reads(mode, [a["id"] for a in shown])
    if request.args.get("read") == "1" and (ticker or direction):
        reads = {k: [r for r in rs if (not ticker or r["ticker"] == ticker) and (not direction or r["direction"] == direction)]
                 for k, rs in reads.items()}
    return {"stories": group(shown, reads), "next_before": next_before, "mode": mode, "scope": scope}


@api_bp.route("/clock", methods=["GET"])
def market_clock():
    """Where the New York trading day stands: regular, pre, post or closed. Holidays and early closes come from
    the Quantitator's calendar where it is installed; otherwise weekdays 9:30 to 4:00 count as open."""
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/New_York"))
    minute, close = now.hour * 60 + now.minute, 960
    try:
        from quantitator import session, EARLY_CLOSE
        state, close = session(now.timestamp()), EARLY_CLOSE.get(now.strftime("%Y-%m-%d"), 960)
    except ImportError:
        state = None if now.weekday() >= 5 else "regular" if 570 <= minute < 960 else "extended" if 240 <= minute < 1200 else None
    if state == "extended":
        state = "pre" if minute < 570 else "post"
    return {"session": state or "closed", "closes_at": f"{close // 60}:{close % 60:02d}" if state == "regular" else None}
