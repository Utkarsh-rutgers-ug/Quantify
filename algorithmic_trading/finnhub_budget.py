"""One Finnhub budget for everything on this machine that calls it with the app's key.

Finnhub allows 60 calls a minute. The quote sampler, the news readers, the market briefing, the Quantitator's
quotes and research downloads each asked on their own, so market hours ran over: on Dec 17 the quote sampler alone
logged 651 failed calls between 09:30 and 16:00, 519 of them rate-limit answers. Now every call is noted in one small
SQLite file that every process shares, and each kind of caller stops at its own line in any 60 seconds, so the calls
that trade go first:
- "trading", the Quantitator's quotes and a quote, order or watch someone asked for: up to the limit;
- "news", the news readers, the market briefing and research news downloads: up to the limit less 5;
- "background", the quote sampler: up to the limit less 15.
The limit is FINNHUB_PER_MINUTE (1 to 60, default 55). A caller marks its calls with `with calls_as("news"):`;
anything unmarked counts as trading. The app's calls never wait for room: one that doesn't fit fails at once, as a
refused call did before. Research downloads may wait. A 429 from Finnhub can mean something called outside the budget
(or that Finnhub counts differently), so then every caller pauses COOL seconds.

The budget is on only where FINNHUB_BUDGET_FILE is set: run.py, worker.py and research downloads set it with
use_app_file(), which also takes FINNHUB_PER_MINUTE from the app's .env, so every process keeps the same limit. Tests
leave it off. If the file can't be used, calls go ahead as before and the log says so once.
"""
import logging
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

COOL = 15
FILE = Path(__file__).resolve().parent / "instance" / "finnhub_budget.sqlite"
log = logging.getLogger(__name__)
_kind = ContextVar("finnhub_kind", default="trading")
_warned = False


def use_app_file():
    """Turn the budget on for this process, with the app's file and the limit in the app's .env (nothing else of it)."""
    os.environ.setdefault("FINNHUB_BUDGET_FILE", str(FILE))
    env = FILE.parent.parent / ".env"
    if "FINNHUB_PER_MINUTE" not in os.environ and env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("FINNHUB_PER_MINUTE="):
                os.environ["FINNHUB_PER_MINUTE"] = line.split("=", 1)[1].strip()


def lines():
    limit = min(60, max(1, int(os.getenv("FINNHUB_PER_MINUTE") or 55)))
    return {"trading": limit, "news": max(1, limit - 5), "background": max(1, limit - 15)}


@contextmanager
def calls_as(kind):
    """Finnhub calls made inside count as this kind."""
    token = _kind.set(kind)
    try:
        yield
    finally:
        _kind.reset(token)


def current():
    return _kind.get()


def _unusable(exc):
    global _warned
    if not _warned:
        log.warning("The Finnhub budget file can't be used (%s), so calls go ahead without it.", exc)
        _warned = True
    return True


def take(kind, wait=0.0):
    """Note one call of this kind if the budget has room for it within `wait` seconds; False if it hasn't. Waiting
    for another process to finish with the file counts against `wait` too."""
    path = os.getenv("FINNHUB_BUDGET_FILE")
    if not path:
        return True
    line, deadline = lines()[kind], time.monotonic() + wait
    while True:
        left = deadline - time.monotonic()
        try:
            with closing(sqlite3.connect(path, timeout=max(0.05, min(1.0, left)), isolation_level=None)) as db:
                db.execute("create table if not exists call(at real)")
                db.execute("begin immediate")
                now = time.time()  # stamped once the file is ours, so waiting for it can't age the stamp
                db.execute("delete from call where at <= ?", (now - 60,))
                calls = [at for (at,) in db.execute("select at from call order by at")]
                if len(calls) < line:
                    db.execute("insert into call values (?)", (now,))
                db.execute("commit")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                return _unusable(exc)
            if time.monotonic() >= deadline:
                return False
            continue
        except sqlite3.Error as exc:
            return _unusable(exc)
        if len(calls) < line:
            return True
        free = calls[len(calls) - line] + 60  # when enough of the minute's calls have aged out for this line
        if free - now >= deadline - time.monotonic():
            return False
        time.sleep(max(0.05, free - now))


def refused(kind):
    """Finnhub answered 429: fill the budget for COOL seconds."""
    log.warning("Finnhub refused a %s call (429); every Finnhub caller pauses %d s.", kind, COOL)
    path = os.getenv("FINNHUB_BUDGET_FILE")
    if not path:
        return
    try:
        with closing(sqlite3.connect(path, timeout=1, isolation_level=None)) as db:
            db.execute("create table if not exists call(at real)")
            db.execute("begin immediate")
            db.executemany("insert into call values (?)", [(time.time() - 60 + COOL,)] * lines()["trading"])
            db.execute("commit")
    except sqlite3.Error as exc:
        _unusable(exc)
