# Quantify — Paper Trading Simulator

A local Flask app that simulates stock trading with virtual money. Finnhub
quotes are sampled into the local SQLite database, creating private price
history over time without relying on a paid candle-history endpoint. A local,
rule-based risk advisor operates on the history available in the database.

## Setup

1. Create a virtual environment and install dependencies:
   ```
   python -m venv .venv
   source .venv/bin/activate   # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env` and add your Finnhub key:
   ```
   cp .env.example .env
   ```

3. Export the variables (or use `python-dotenv` / your shell's `.env` support)
   and run:
   ```
   python run.py
   ```

The app runs at `http://127.0.0.1:5001`. Port 5000 is commonly occupied by
macOS AirPlay Receiver; change `APP_PORT` in `.env` if needed.

## Security note

Never put a real API key in a tracked file. Keep it in `.env`, which is
already ignored by Git.

An earlier checkpoint contained a Finnhub key in a test file. Revoke that
key with Finnhub and replace it directly in the ignored local `.env`.
Removing a literal from the current source does not remove past Git copies.
History cleanup is a separate, explicitly approved operation. Do not paste
keys into chat or log exception URLs. Finnhub errors now use fixed messages.

## Trade input contract

`POST /api/trades` takes exactly `user_id`, `ticker`, `side`, and `quantity`.
IDs and quantities must be positive JSON integers (no booleans, fractions,
or numeric strings). Quantity and accumulated position size are bounded by
the signed 32-bit integer range. Symbols support 1–10 uppercase letters,
digits, dots and hyphens, starting with a letter; whitespace/case normalize.
Execution price is the server's stored quote. If that quote is more than a
minute old the server asks Finnhub again first; if Finnhub cannot answer, the
order is refused with a 502. The response carries `price_as_of` and
`price_age_seconds`, because on a closed market a fresh quote is still the
last close. Client-supplied
`price` is rejected. Non-finite, zero, negative prices and overflowing trade
values are rejected before changing balances. Orders in one app process run
one at a time. There is no authentication.

## News ingestion — first increment

Two public feeds: BBC News Business and CNBC Top News. This collects only
feed headlines, short summaries, publisher links, publication timestamps,
and the time Quantify first observed an article. It does not scrape article
pages or transcripts. Feed coverage is a moving window, not a full archive.
Publisher attribution is retained. Review publisher feed terms before any
public redistribution or commercial deployment.

With the virtual environment active, collect once from the app folder:

```bash
flask --app app news-fetch
flask --app app news-fetch --source cnbc-top
```

The next app startup adds only the new `news_articles` table through the
existing `create_all()` mechanism; no existing trading tables are changed.
Collection is manual. Web startup and GET requests never fetch feeds.
Each source is isolated: failure is reported and other feeds still run.
Repeated collection deduplicates per source and canonical publisher URL.
Existing observations remain unchanged when a publisher revises a headline;
revision capture and cross-publisher story clustering are future work.

Read the stored metadata:

```text
GET /api/news/sources
GET /api/news?limit=20
GET /api/news?ticker=MSFT
GET /api/news?q=chip+export&topic=Politics&start=2026-11-01&end=2026-11-22
GET /api/news?person=jim-cramer
```

Results are newest published first with a `total`. Pass `offset` to retrieve
the next page; limit is 1–100. `ticker` matches the symbol as written in the
text and, for the companies named in `paper_replay.ALIASES`, the company name.
`topic` is the label the local classifier stored when the article was
collected. Unknown publication times stay null rather than being replaced
with retrieval time.

Merck & Co. (NYSE: MRK) is the first company focus. MRK, Merck & Co.,
Keytruda and Gardasil mentions are explicit candidates; bare "Merck" is
marked ambiguous. Merck KGaA/Group/Darmstadt references alone are excluded.
These keyword flags are candidates, not verified claims. A Cramer mention
does not prove he made a statement or recommendation. No contrarian trading
strategy, sentiment scoring or automatic news trades are implemented.

Source reliability, claim confidence, market relevance and expected impact
are separate null fields until their methodologies exist. A later increment
can add carefully selected smaller outlets, primary Merck disclosures, and
attributed Cramer statements with fixed observation times for evaluation.
The dashboard has no news panel yet; this increment provides the parser,
storage, command and API.

Offline regression checks (temporary in-memory databases):

```bash
python test_security_trading.py
python test_news.py
```

## API overview

| Method | Path | Description |
|---|---|---|
| POST | `/api/users` | Create a user + virtual cash account (default $100,000) |
| GET | `/api/account/<user_id>` | Cash balance, positions, total equity |
| GET | `/api/quote/<ticker>` | Newest stored quote with its age; never calls Finnhub |
| POST | `/api/quote/<ticker>` | Ask Finnhub now and store the quote if it moved |
| GET | `/api/quotes?tickers=AAPL,MSFT` | Newest stored quote for several symbols |
| GET | `/api/symbols?q=` | Search market symbols |
| GET | `/api/chart/<ticker>?range=24h` | Stored prices for 24h/1w/1m/1y/all, or `start=`/`end=` |
| GET/POST | `/api/watchlist` | List watched symbols with what is stored; add one |
| DELETE | `/api/watchlist/<ticker>` | Stop collecting a symbol; its history stays |
| POST | `/api/prices/backfill` | Download the hourly bars the watchlist is missing |
| POST | `/api/trades` | Execute a simulated BUY/SELL against virtual cash |
| GET | `/api/trades?user_id=` | Trade history |
| GET | `/api/positions?user_id=` | Current holdings with live valuation |
| GET | `/api/performance?user_id=` | Equity curve + gain/loss summary |
| GET | `/api/risk/<ticker>` | Local risk/volatility/signal assessment for one ticker |
| GET | `/api/risk/portfolio?user_id=` | Risk rollup across a user's whole portfolio |
| GET | `/api/overview` | Every table: row count, first and last timestamp |
| GET | `/api/coverage` | Rows written per UTC day in each table |
| GET | `/api/news` | Saved articles, newest published first: `q`, `source`, `topic`, `ticker`, `start`, `end`, `offset` |
| GET | `/api/assistant/briefings` | All briefings, paged; `/<id>` returns report and evidence |
| POST | `/api/assistant/collect` | One collection now: news, quotes, briefing |
| GET/POST | `/api/events` | List events; create one from an article and ticker |
| GET | `/api/events/<id>/response` | Price response from stored samples or bars |

History routes are newest first and return `total`. Every timestamp is
ISO-8601 UTC ending in `Z`; `start` and `end` accept that or epoch milliseconds.

Pages: `/` is the dashboard, `/static/explorer.html` pages through the raw rows
of every table with a CSV download and lists the days that have data, `/research/ptc` opens the PTC example and
any stored event, and `/quantitator` lists the Quantitator paper decisions.

## How the risk advisor works

`risk_engine.py` is pure Python/pandas math over cached price history — no
external API calls, no black box:

- **Volatility**: standard deviation of daily returns, annualized
- **Average true range**: mean daily high-low range as % of close
- **Momentum**: 5-day vs 20-day moving average gap
- **Drawdown**: worst peak-to-trough decline in the lookback window
- **Risk level** (Low/Medium/High) and a BUY/HOLD/SELL **signal**, each with
  a plain-English `reasoning` list explaining exactly which numbers drove it

This is a heuristic for the simulation, not investment advice.

## Local history behavior

- Only the watchlist decides what is collected. Reading a chart or a quote
  never adds a symbol and never calls Finnhub.
- While `python run.py` (or `worker.py`) is active, watched tickers are checked
  every 30 seconds by default. Change `QUOTE_SAMPLE_INTERVAL_SECONDS` in `.env`.
  A check stores a row only when the price or its market time has changed,
  plus one row for the last moment the old quote was seen. A chart places a
  sample at its market time, not at the time it was collected.
- Each cycle checks at most 25 tickers by default. Larger watchlists rotate
  fairly across cycles; adjust `QUOTE_SAMPLE_MAX_PER_CYCLE` cautiously.
- `flask --app app backfill-prices` downloads free hourly bars from Yahoo for
  every watched ticker into the `prices` table, so days nobody sampled are
  still covered. Run it again at any time; it only adds what is missing.
- A chart shows samples and hourly bars on one time axis, each point labelled
  with its source. Named ranges end at the ticker's newest stored point. A
  window with more than about 1,500 points is thinned to the lowest and
  highest point of each slice of time; `raw_points` says how many it holds,
  and asking for a narrower `start`/`end` returns the raw points.
- The risk advisor uses one bar per trading day built from those prices and
  refuses to rate a symbol whose last 21 stored days are not consecutive.
