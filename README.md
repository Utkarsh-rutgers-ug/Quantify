# Quantify: Trading & Portfolio Analytics

A local Flask app for paper trading, market news and portfolio analytics. At its centre is
the Quantitator, a news-driven trading engine that judges headlines with its own locally
trained models and trades a $100,000 paper account of its own.

![The Quantitator's live paper account against the same money left in SPY](docs/quantitator-live.png)

*The Quantitator's live account (v7.1) on Dec 30, 2026, four weeks after it started with
$100,000 on Dec 2: down 2.02%, against a 0.32% loss for the same money left in SPY. This is
its real record, not a backtest.*

## What it does

- Paper accounts with cash balances, positions, trade history and equity curves, with every
  order checked against cash and holdings
- Weighted-average cost basis, realized and unrealized P/L, and total equity
- Finnhub quotes collected on a schedule, rotating fairly through large watchlists
- One Finnhub rate budget shared by every process, so orders and the Quantitator's quotes
  go first when the free tier's 60 calls a minute run short
- Hourly price history from Yahoo, with charts from 24 hours to all history
- News from BBC, CNBC, the Federal Reserve, Google News, Yahoo Finance and Finnhub, with
  publication times, retrieval times and source links
- A financial-news topic classifier trained locally from labelled examples
- Briefings every five minutes, saved with their sources, failures and data timestamps
- Rule-based risk signals: concentration, cash exposure, unrealized loss and volatility
- Chat with a local model through Ollama, with read-only access to the selected paper account
- Event studies comparing news times with stock and benchmark prices
- The Quantitator, compared version against version

## Tech stack

Python, Flask, SQLite, pandas, REST APIs, JavaScript, HTML/CSS, Ollama

## The Quantitator

The Quantitator trades its own $100,000 paper account, separate from the user accounts. It
reads new headlines that name an S&P 500 or watched company, judges them with its own
locally trained models (not an LLM), and decides during the trading session what to buy,
hold or sell. A short position in SPY offsets part of the market's moves. The chat model
only relays its decisions.

Every release is a new version with its own live ledger. Each version is also replayed on
the same past news and prices, so the `/quantitator` page compares them side by side
against SPY. The page also keeps a record of each news channel: how often it was first with
a story and how often it was right.

The current version, v7.1, has traded live since Dec 2, 2026; the screenshot above shows
its record. A newer engine is being tested on past data and is not part of the app yet.

The trading engine (`quantitator.py`) and its live price stream are not part of this
repository. Without them the rest of Quantify runs normally, and the Quantitator page says
the engine is private.

## The models

The news classifier in `news_model.py` is a multinomial naive Bayes model over words and
adjacent word pairs. It assigns financial-news topics such as earnings, regulation,
monetary policy and company news. Collection is handled by explicit feed and quote clients;
the classifier does not browse the web.

It reached 76.22% topic accuracy on 3,352 validation examples after normalized duplicate
removal, against a 21.93% majority-class baseline. Some rare topics performed poorly. These
are classification results, not stock-return or trading results. See the
[evaluation record](algorithmic_trading/docs/news-model-evaluation.json).

Chat runs on a local model through Ollama. It explains the collected evidence, writes
briefings, and answers questions about the selected trader's cash, positions and recent
trades. It does not collect sources, train the classifier, judge news for the Quantitator
or place orders.

## Run locally

Python 3.11 or newer is required. From the repository root:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp algorithmic_trading/.env.example algorithmic_trading/.env
```

Set `FINNHUB_API_KEY` in `algorithmic_trading/.env`, then start the application:

```bash
.venv/bin/python run.py
```

Open [localhost:5001](http://127.0.0.1:5001/). On Windows, use `.venv\Scripts\python.exe`
in place of `.venv/bin/python`.

For chat and generated briefings, install [Ollama](https://ollama.com/), pull a chat model,
and set `QUANTIFY_CHAT_MODEL` in `.env` to its name (the default is `mimo-v2.6:9b-q4_K_M`).
Without Ollama, Quantify still collects and saves evidence, but it cannot write chat replies
or briefing interpretations.

Model weights and datasets are not included in the repository. Until the news classifier
is trained, collected news is marked as unclassified; trading and collection work as usual.
To train it, give `news_model.py` two CSV files of labelled headlines, each with a `text`
column and a `label` column (the topic's number in `news_model.LABELS`):

```bash
cd algorithmic_trading
../.venv/bin/python news_model.py training.csv validation.csv
```

## Collection and persistence

`run.py` starts the web application and background collection. Watched symbols are sampled
every 30 seconds by default. The news briefing runs on startup and then every five minutes,
with at most one collection per five-minute slot.

Finnhub's free tier allows 60 calls a minute. `run.py` and `worker.py` share one budget,
kept in a small SQLite file under `instance/`: orders, quotes someone asked for and the
Quantitator's own quotes come first, then news, then the background sampler. Set the limit
with `FINNHUB_PER_MINUTE` in `.env` (default 55).

For collection without the web server:

```bash
.venv/bin/python algorithmic_trading/worker.py
```

Closing a browser does not stop collection. Stopping the worker, shutting down the computer,
or letting it sleep pauses collection. Restarting resumes new collection; missed periods are
not reconstructed automatically.

Quotes, accounts, trades, news and briefings are stored in the local database. The last 24
briefings are selectable in the interface; older records remain stored. Chat history is kept
in browser memory and clears on reload or a trader change.

## Limitations

This is a local research application. The trader selector is not authentication, and the
existing deployment entrypoints do not make it suitable for unrestricted public access.

News coverage is limited to the configured feeds. A recently retrieved quote may still have
an old market timestamp. Charts represent collected observations, not complete exchange
history. The risk advisor needs at least 21 daily observations and uses fixed rules.

AI interpretations can be wrong. The application exposes the evidence and its timestamps so
those interpretations can be checked. News/price associations do not establish causation or
demonstrate a profitable strategy.

## Planned work

Deployment work includes authentication, database migrations, PostgreSQL validation and
worker health reporting. Hosted collection will use a separate worker process from the web
application.

Research work includes measuring news-related price responses, evaluating forecasts without
look-ahead bias, and expanding source coverage to company and government statements.
Portfolio concentration, diversification and source reliability analysis remain planned.
Rule-based risk assessments will stay separate from experimental forecasts.

## Development

The [application documentation](algorithmic_trading/README.md) covers setup, the trade
input contract, the API, the risk advisor and how price history is collected. Run the tests
from `algorithmic_trading`:

```bash
cd algorithmic_trading
../.venv/bin/python -m unittest discover -p 'test_*.py'
```

Credentials, databases, trained weights, training data and personal development notes are
excluded from version control. Keep real keys in the ignored `.env` file. Code licensing is
described in [LICENSE](LICENSE); datasets and model weights have their own terms.

## Contributor

Quantify is built and maintained by Utkarsh Sharma
([@Utkarsh-rutgers-ug](https://github.com/Utkarsh-rutgers-ug)).
