"""Quantitator's separate research ledger. Every fill uses a later observation."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from flask import Blueprint, abort, make_response, render_template, request
from research.replay_archive import DB, NY, connection

panel = Blueprint("paper_replay", __name__)
ALIASES = {"A":"Agilent", "AA":"Alcoa", "AAP":"Advance Auto Parts","AAPL":"Apple","GOOGL":"Alphabet|Google",
           "MSFT":"Microsoft","QBTS":"D-Wave","QUBT":"Quantum Computing Inc","S":"SentinelOne","PTC":"PTC Inc"}
STARTING_CASH = 100000
ORDER_BUDGET = 5000
FEE = 0.0005

def ledger(c):
    c.execute("""create table if not exists decision(mode text,ticker text,stamp integer,action text,
        reason text,held integer,cash real,fill text,price real,headline text, primary key(mode,ticker,stamp))""")
    columns = {row[1] for row in c.execute("pragma table_info(decision)")}
    if "order_qty" not in columns:
        c.execute("alter table decision add column order_qty integer not null default 0")
        c.execute("update decision set order_qty=1 where action in ('BUY','SELL')")
    if "fill_qty" not in columns:
        c.execute("alter table decision add column fill_qty integer not null default 0")
        c.execute("update decision set fill_qty=1 where fill is not null")

def relevant(ticker, news):
    pattern = r"\$"+re.escape(ticker)+r"\b"
    if ticker in ALIASES:
        pattern += r"|\b(?:"+ALIASES[ticker]+r")\b"
    return next((title for title in news if re.search(pattern,title,re.I)),None)

def regular(stamp):
    clock=datetime.fromtimestamp(stamp,NY)
    return clock.weekday()<5 and 570<=clock.hour*60+clock.minute<960

def step(c,mode,ticker,stamp,quote_time,price,opening,momentum,headline,fresh,execution_time):
    previous=c.execute("select action,stamp,held,cash,order_qty from decision where mode=? and ticker=? order by stamp desc limit 1",(mode,ticker)).fetchone()
    old,then,held,cash,pending=previous or ("HOLD",0,0,STARTING_CASH,0)
    if stamp<=then: return
    fill=None
    fill_qty = 0
    expiry=7200 if mode=="replay" else 600
    eligible_time = then < execution_time if mode == "live" else then <= execution_time
    if fresh and eligible_time and stamp-then<=expiry and regular(execution_time):
        if old == "BUY":
            unit_cost = opening * (1 + FEE)
            fill_qty = min(pending, int(min(cash, ORDER_BUDGET) / unit_cost))
            if fill_qty:
                held += fill_qty
                cash -= fill_qty * unit_cost
                fill = "BUY"
        elif old == "SELL":
            fill_qty = min(pending, held)
            if fill_qty:
                held -= fill_qty
                cash += fill_qty * opening * (1 - FEE)
                fill = "SELL"
    quantity = 0
    action, reason = "HOLD", "No qualifying news and price signal"
    if not fresh:
        reason = "Missing, stale or outside-session price"
    elif held and momentum is not None and momentum <= -0.005:
        quantity = min(held, max(1, int(ORDER_BUDGET / price)))
        action, reason = "SELL", "Price decline of at least 0.5%"
    elif headline and momentum is not None and momentum >= 0.005:
        quantity = int(min(cash, ORDER_BUDGET) / (price * (1 + FEE)))
        if quantity:
            action, reason = "BUY", "Recent company headline and price rise of at least 0.5%"
        else:
            reason = "Available order budget cannot cover one share"
    c.execute("""insert into decision
        (mode,ticker,stamp,action,reason,held,cash,fill,price,headline,order_qty,fill_qty)
        values(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mode,ticker,stamp,action,reason,held,cash,fill,price,headline,quantity,fill_qty))

def replay():
    with connection() as c:
        ledger(c)
        c.execute("delete from decision where mode='replay'")
        prior={}
        for ticker,start,end,opening,close in c.execute("select ticker,start,end,o,c from bar order by end,ticker"):
            # Only completed bars and previously available headlines inform the decision.
            news=(r[0] for r in c.execute("select title from headline where available between ? and ? order by available desc,url",(end-86400,end)))
            previous=prior.get(ticker)
            move=close/previous-1 if previous else None
            step(c,"replay",ticker,end,end,close,opening,move,relevant(ticker,news),True,start)
            prior[ticker]=close

PRIVATE = "The Quantitator's trading engine is private and is not part of the public repository."


def engine():
    """The Quantitator's trading engine, or a 404 explaining it is private."""
    try:
        import quantitator
    except ImportError:
        abort(make_response({"error": PRIVATE}, 404))
    return quantitator


@panel.get("/quantitator")
def monitor():
    with connection() as c:
        ledger(c)
    from importlib.util import find_spec
    return render_template("monitor.html", private=PRIVATE if find_spec("quantitator") is None else None)


# Read-only JSON history. These routes open the ledger read-only and decide nothing.

def read_only():
    c = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c

def utc_text(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if seconds is not None else None

def archive_page(table, tests, clock, order):
    """One page of an archive table, newest first, and how many rows match in all.

    tests are (SQL test, value) pairs; a test without a value is left out.
    The start and end query parameters are applied to the `clock` column.
    """
    from routes import time_range
    if not DB.exists():
        raise ValueError("No Quantitator archive has been built yet.")
    tests = [(test, value) for test, value in tests if value]
    for test, moment in zip((clock + " >= ?", clock + " <= ?"), time_range()):
        if moment:
            tests.append((test, int(moment.replace(tzinfo=timezone.utc).timestamp())))
    where = " where " + " and ".join(test for test, _ in tests) if tests else ""
    values = [value for _, value in tests]
    limit = min(max(request.args.get("limit", 100, type=int), 1), 1000)
    offset = max(request.args.get("offset", 0, type=int), 0)
    with closing(read_only()) as c:
        total = c.execute(f"select count(*) from {table}{where}", values).fetchone()[0]
        rows = c.execute(f"select * from {table}{where} order by {order} limit ? offset ?",
                         values + [limit, offset]).fetchall()
    return {"total": total, "limit": limit, "offset": offset}, rows

@panel.get("/api/quantitator/decisions")
def decisions():
    """Every decision row, HOLD included. Filters: mode, ticker, action, start, end."""
    try:
        page, rows = archive_page("decision", [
            ("mode = ?", request.args.get("mode")), ("ticker = ?", request.args.get("ticker", "").upper()),
            ("action = ?", request.args.get("action", "").upper())], "stamp", "stamp desc, ticker")
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return dict(page, decisions=[dict(r, stamp=utc_text(r["stamp"])) for r in rows])

@panel.get("/api/quantitator/headlines")
def headlines():
    """Archived headlines. Filters: q (words in the title), publisher, start, end by publication time."""
    tests = [("publisher = ?", request.args.get("publisher"))]
    tests += [("title like ?", f"%{word}%") for word in request.args.get("q", "").split()]
    try:
        page, rows = archive_page("headline", tests, "published", "published desc, url")
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return dict(page, headlines=[dict(r, published=utc_text(r["published"]), available=utc_text(r["available"]))
                                 for r in rows])

@panel.get("/api/quantitator/bars")
def bars():
    """The archive's hourly bars. Filters: ticker, start, end by bar start."""
    try:
        page, rows = archive_page("bar", [("ticker = ?", request.args.get("ticker", "").upper())],
                                  "start", "start desc, ticker")
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return dict(page, bars=[{"ticker": r["ticker"], "start": utc_text(r["start"]), "end": utc_text(r["end"]),
                             "open": r["o"], "high": r["h"], "low": r["l"], "close": r["c"], "volume": r["v"]}
                            for r in rows])

def archive_overview():
    """Row count and time span of each archive table, for /api/overview."""
    if not DB.exists():
        return []
    clocks = {"decision": "stamp", "headline": "published", "bar": "start", "retrieval": "null"}
    with closing(read_only()) as c:
        return [{"database": "quantitator", "table": table, "rows": rows,
                 "first_at": utc_text(first), "last_at": utc_text(last)}
                for table, clock in clocks.items()
                for rows, first, last in c.execute(f"select count(*), min({clock}), max({clock}) from {table}")]

def per_symbol(rows):
    """Replay a ledger where every symbol has its own $100,000: each account, the total after every cycle, the fills."""
    from itertools import groupby
    names = sorted({r["ticker"] for r in rows})
    accounts = {t: {"ticker": t, "held": 0, "cash": STARTING_CASH, "fills": 0, "price": None, "action": None} for t in names}
    curve, fills, latest, invested = [], [], [], []
    for stamp, cycle in groupby(rows, key=lambda r: r["stamp"]):
        latest = [dict(r, stamp=utc_text(stamp)) for r in cycle]
        for r in latest:
            a = accounts[r["ticker"]]
            a.update(held=r["held"], cash=r["cash"], action=r["action"], price=r["price"] or a["price"])
            a["fills"] += bool(r["fill"])
        # Shares are valued at the latest price seen; a cycle where a held symbol has no price yet has no total.
        values = [a["cash"] + a["held"] * a["price"] if a["price"] else a["cash"] if not a["held"] else None
                  for a in accounts.values()]
        total = None if None in values else round(sum(values), 2)
        curve.append([stamp * 1000, total])
        invested.append(1 - sum(a["cash"] for a in accounts.values()) / total if total else None)
        fills += [dict(r, value=total) for r in latest if r["fill"]]
    for a in accounts.values():
        a["value"] = a["cash"] + a["held"] * (a["price"] or 0)
        a["gain"] = a["value"] - STARTING_CASH
    return list(accounts.values()), curve, fills, latest, invested


@panel.get("/api/quantitator/portfolio")
def portfolio():
    """One ledger's whole run: value after every cycle, each stock's account or gain, the fills and the latest cycle.

    Ledgers named live-vN or test-vN are one shared $100,000 account. The first rule's ledgers
    (replay, live) give each symbol its own $100,000, so they start with $100,000 per symbol.
    """
    mode = request.args.get("mode", "replay")
    if not DB.exists():
        return {"error": "No Quantitator archive has been built yet."}, 400
    if mode.startswith(("live-", "test-")):
        return shared_portfolio(mode)
    with closing(read_only()) as c:
        rows = c.execute("select * from decision where mode=? order by stamp, ticker", (mode,)).fetchall()
    accounts, curve, fills, latest, _ = per_symbol(rows)
    # What the same money would have done sitting in SPY for the whole run, where SPY was watched.
    spy = [[r["stamp"] * 1000, r["price"]] for r in rows if r["ticker"] == "SPY" and r["price"]]
    start = STARTING_CASH * len(accounts)
    return {"mode": mode, "start": start, "decisions": len(rows), "fills": fills[::-1],
            "accounts": accounts, "curve": curve, "latest": latest,
            "spy": [[t, round(start * price / spy[0][1], 2)] for t, price in spy]}


def news_tables(c):
    """Whether the versioned news ledgers exist yet; the engine creates them on its first cycle."""
    return all("mode" in {r[1] for r in c.execute(f"pragma table_info({table})")} for table in ("judgment", "snapshot"))


def shared_portfolio(mode):
    """A one-account ledger (live-vN or test-vN): its value each cycle, each stock's gain, fills and latest cycle."""
    fee_at, start = engine().fee_at, engine().STARTING_CASH
    # v6 to v7 paid more before and after hours; older ledgers always paid the flat fee, and later ones never trade then.
    by_session = re.fullmatch(r"(live|test)-v(\d+(?:\.\d+)?)", mode) is not None and float(mode.split("-v")[1]) >= 6
    with closing(read_only()) as c:
        if not news_tables(c):
            return {"mode": mode, "start": start, "decisions": 0, "fills": [], "accounts": [], "curve": [], "latest": [], "spy": []}
        rows = c.execute("select * from decision where mode=? order by stamp, ticker", (mode,)).fetchall()
        snaps = c.execute("select stamp, value, spy from snapshot where mode=? order by stamp", (mode,)).fetchall()
    accounts = {}
    for r in rows:
        a = accounts.setdefault(r["ticker"], {"ticker": r["ticker"], "fills": 0, "flow": 0.0, "price": None, "hedge": False})
        # Only the hedge is ever held short: SPY, sold against the stocks from v7 on.
        a.update(held=r["held"], price=r["price"] or a["price"], hedge=a["hedge"] or r["held"] < 0)
        if r["fill"]:
            a["fills"] += 1
            # Money in from sells, out for buys, after the cost of each trade (more before and after hours).
            fee = fee_at(r["stamp"]) if by_session else engine().FEE
            a["flow"] += r["fill_qty"] * r["price"] * ((1 - fee) if r["fill"] == "SELL" else -(1 + fee))
    for a in accounts.values():
        a["value"] = a["held"] * (a["price"] or 0)
        a["gain"] = a["flow"] + a["value"]
    last = rows[-1]["stamp"] if rows else None
    spy = [(t, p) for t, _, p in snaps if p]
    return {"mode": mode, "start": start, "decisions": len(rows),
            "fills": [dict(r, stamp=utc_text(r["stamp"]), hedge=accounts[r["ticker"]]["hedge"])
                      for r in reversed(rows) if r["fill"]],
            "accounts": sorted(accounts.values(), key=lambda a: (not a["hedge"], -a["held"], a["ticker"])),
            "curve": [[t * 1000, v] for t, v, _ in snaps],
            "latest": [dict(r, stamp=utc_text(r["stamp"])) for r in rows if r["stamp"] == last],
            "spy": [[t * 1000, round(start * p / spy[0][1], 2)] for t, p in spy]}


def edge(steps, start=None):
    """What a run earned beyond its market exposure, in %: its return less what SPY paid on the share it had invested.

    steps: [(value, share of value invested, SPY price)] in time order. A run that sat in cash while SPY
    fell is not credited for the fall it missed, and one fully invested is not blamed for the market's.
    start: the money it began with, where that came before its first step.
    """
    steps = [s for s in steps if s[0] and s[2] and s[1] is not None]
    if len(steps) < 2:
        return None
    market = sum(w * (spy / before - 1) for (_, w, before), (_, _, spy) in zip(steps, steps[1:]))
    return round((steps[-1][0] / (start or steps[0][0]) - 1 - market) * 100, 2)


def shared_edge(mode):
    with closing(read_only()) as c:
        if not news_tables(c):
            return None
        # From the $100,000: the first snapshot comes after the first trades have paid their costs.
        return edge([(v, (v - cash) / v if v else None, spy) for cash, v, spy in
                     c.execute("select cash, value, spy from snapshot where mode=? order by stamp", (mode,))],
                    engine().STARTING_CASH)


def edge_split(mode, run):
    """A hedged ledger's edge in two parts, the picks' and the SPY short's: each one's gain less what SPY paid on
    the share of the account it held. The short only offsets the market, so its part stays near zero. None for a
    ledger that was never short. run is shared_portfolio(mode)."""
    if not any(a["hedge"] for a in run["accounts"]):
        return None
    with closing(read_only()) as c:
        snaps = c.execute("select stamp, value, spy from snapshot where mode=? order by stamp", (mode,)).fetchall()
        rows = c.execute("select stamp, ticker, held, price from decision where mode=? order by stamp", (mode,)).fetchall()
    held, price, k, shares = {}, {}, 0, []
    for stamp, value, spy in snaps:
        while k < len(rows) and rows[k]["stamp"] <= stamp:
            r = rows[k]
            held[r["ticker"]], price[r["ticker"]] = r["held"], r["price"] or price.get(r["ticker"])
            k += 1
        worth = [n * price[t] for t, n in held.items() if n and price.get(t)]
        if value and spy:
            shares.append((sum(w for w in worth if w > 0) / value, sum(w for w in worth if w < 0) / value, spy))
    market = lambda side: sum(a[side] * (b[2] / a[2] - 1) for a, b in zip(shares, shares[1:]))
    start = engine().STARTING_CASH
    picks = sum(a["gain"] for a in run["accounts"] if not a["hedge"]) / start - market(0)
    hedge = sum(a["gain"] for a in run["accounts"] if a["hedge"]) / start - market(1)
    return {"picks": round(picks * 100, 2), "hedge": round(hedge * 100, 2)}


@panel.get("/api/quantitator/versions")
def versions():
    """Every version side by side on the shared test window, as % returns, plus each one's live record."""
    q = engine()
    VERSIONS, VERSION, TEST_START, TEST_END = q.VERSIONS, q.VERSION, q.TEST_START, q.TEST_END

    def percent(curve, start=None):
        """Each point as a % change from `start`, the money the run began with. v1's replay began before the
        window, so it counts from the window's first point."""
        points = [p for p in curve if p[1]]
        if not points:
            return []
        start = start or points[0][1]
        return [[t, round((v / start - 1) * 100, 3)] for t, v in points]

    def summary(run):
        curve = percent(run["curve"], run.get("start"))
        traded = [a for a in run["accounts"] if a["fills"] and not a.get("hedge")]  # the hedge is not a pick
        return {"mode": run["mode"], "curve": curve, "return": curve[-1][1] if curve else None,
                "trades": sum(not f.get("hedge") for f in run["fills"]), "stocks": len(traded),
                "winners": sum(a["gain"] > 0 for a in traded), "spy": percent(run["spy"])}

    if not DB.exists():
        return {"versions": [], "window": None}
    with closing(read_only()) as c:
        first = c.execute("select * from decision where mode='replay' and stamp between ? and ? order by stamp, ticker",
                          (TEST_START, TEST_END)).fetchall()
    accounts, curve, fills, _, invested = per_symbol(first)
    spy = [[r["stamp"] * 1000, r["price"]] for r in first if r["ticker"] == "SPY" and r["price"]]
    spy_at = dict((t, p) for t, p in spy)
    rows = []
    for version, about in VERSIONS.items():
        if version == "v1":
            test = summary({"mode": "replay", "curve": curve, "accounts": [dict(a, gain=0) for a in accounts],
                            "fills": fills, "spy": spy})
            test["winners"] = None  # each symbol's gain inside the window is not separable from its earlier trades
            test["edge"] = edge([(v, w, spy_at.get(t)) for (t, v), w in zip(curve, invested)])
            rows.append({"version": version, "about": about, "current": version == VERSION, "test": test, "live": None})
        else:
            live, test = ({**summary(run), "edge": shared_edge(run["mode"]), "edge_split": edge_split(run["mode"], run)}
                          for run in (shared_portfolio(f"live-{version}"), shared_portfolio(f"test-{version}")))
            rows.append({"version": version, "about": about, "current": version == VERSION,
                         "test": test, "live": live if live["curve"] else None})
    market = next((r["test"]["spy"] for r in reversed(rows) if r["test"]["spy"]), [])
    return {"versions": rows, "window": [utc_text(TEST_START), utc_text(TEST_END)], "spy": market,
            "spy_return": market[-1][1] if market else None}


@panel.get("/api/quantitator/judgments")
def judgments():
    """How a ledger read each headline, newest first. Filters: mode (default the live ledger), ticker, direction."""
    mode = request.args.get("mode") or engine().LIVE
    tests = [("mode = ?", mode)] + [(test, value) for test, value in (
        ("ticker = ?", request.args.get("ticker", "").upper()), ("direction = ?", request.args.get("direction"))) if value]
    where = " where " + " and ".join(t for t, _ in tests)
    limit = min(max(request.args.get("limit", 50, type=int), 1), 500)
    offset = max(request.args.get("offset", 0, type=int), 0)
    if not DB.exists():
        return {"total": 0, "judgments": []}
    with closing(read_only()) as c:
        if not news_tables(c):
            return {"total": 0, "judgments": []}
        values = [v for _, v in tests]
        total = c.execute(f"select count(*) from judgment{where}", values).fetchone()[0]
        rows = c.execute(f"select * from judgment{where} order by published desc limit ? offset ?",
                         values + [limit, offset]).fetchall()
    return {"total": total, "judgments": [dict(r, published=utc_text(r["published"]), judged=utc_text(r["judged"]),
                                               lasting=bool(r["lasting"]), acted=bool(r["acted"])) for r in rows]}


@panel.get("/api/quantitator/scorecard")
def channels():
    """Every news channel's record in one ledger: headlines read, stories it broke first, how often it called the move."""
    q = engine()
    if not DB.exists():
        return {"channels": []}
    with closing(read_only()) as c:
        return {"channels": q.scorecard(c, request.args.get("mode") or q.LIVE) if news_tables(c) else []}
