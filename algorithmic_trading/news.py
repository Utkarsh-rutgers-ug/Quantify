"""Small RSS/Atom ingestion pipeline. Fetching is explicit, never on web startup."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from datetime import timedelta
from hashlib import sha256
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, urljoin
import xml.etree.ElementTree as ET

import click
import requests
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
import finnhub_budget
from models import db, NewsArticle, iso
from news_model import classify

# Only these publisher feeds can be fetched; API callers cannot supply URLs.
SOURCES = {
    "bbc-business": {
        "name": "BBC News — Business",
        "url": "https://feeds.bbci.co.uk/news/business/rss.xml",
        "domains": ("bbc.co.uk", "bbc.com"),
    },
    "cnbc-top": {
        "name": "CNBC — Top News",
        "url": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        "domains": ("cnbc.com",),
    },
}
SOURCES.update({
    "fed-releases": {"name": "Federal Reserve", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "domains": ("federalreserve.gov",)},
    "google-business": {"name": "Google News Business", "url": "https://news.google.com/rss/search?q=stocks+OR+earnings+OR+%22stock+market%22+when:1d&hl=en-US&gl=US&ceid=US:en", "domains": ("news.google.com",)},
    # Company headlines for the symbols in ?s=; Yahoo links out to the publishers it carries.
    "yahoo-finance": {"name": "Yahoo Finance", "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?region=US&lang=en-US",
                      "domains": ("yahoo.com", "fool.com", "investors.com", "barrons.com", "marketwatch.com", "zacks.com",
                                  "benzinga.com", "reuters.com", "bloomberg.com", "wsj.com", "cnbc.com", "forbes.com",
                                  "thestreet.com", "businessinsider.com", "investopedia.com", "seekingalpha.com",
                                  "insidermonkey.com", "gurufocus.com", "simplywall.st", "accessnewswire.com",
                                  "globenewswire.com", "prnewswire.com", "businesswire.com")},
})
# Finnhub's market news carries the minute each story came out; it is read with the app's Finnhub key.
SOURCES["finnhub"] = {"name": "Finnhub", "url": "https://finnhub.io/api/v1/news?category=general",
                      "domains": SOURCES["yahoo-finance"]["domains"] + ("finnhub.io", "news.google.com", "cnn.com",
                                                                        "apnews.com", "nytimes.com", "ft.com")}
MAX_BYTES = 2_000_000
MAX_ITEMS = 500


class NewsError(ValueError):
    pass


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value, limit):
    parser = PlainText()
    parser.feed(value or "")
    return " ".join(" ".join(parser.parts).split())[:limit]


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise NewsError("Feed document types and entities are not supported")


def published_time(value):
    if not value:
        return None
    try:
        result = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return None
    # Never invent a timezone or substitute retrieval time for publication time.
    if result.tzinfo is None:
        return None
    try:
        return result.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return None


def canonical_url(value, source):
    try:
        parts = urlsplit(urljoin(source["url"], value))
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or parts.username or parts.password or parts.port not in (None, 80, 443):
            return None
        if not any(host == domain or host.endswith("." + domain) for domain in source["domains"]):
            return None
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "__source", "ocid")]
        return urlunsplit((parts.scheme, host, parts.path, urlencode(sorted(query)), ""))
    except ValueError:
        return None


def symbol_pattern(ticker):
    """Regular expression for a ticker symbol written in running text."""
    # One- and two-letter symbols are ordinary words, so they only count as $A or (A).
    if len(ticker) < 3:
        return rf"\${re.escape(ticker)}\b|\({re.escape(ticker)}\)"
    return rf"\b{re.escape(ticker)}\b"


def name_pattern(name):
    return rf"(?i:\b{re.escape(name)}\b)"


def mentions(pattern):
    """Filter for articles whose title or summary matches a regular expression."""
    return or_(NewsArticle.title.regexp_match(pattern), NewsArticle.summary.regexp_match(pattern))


def classify_mentions(title, summary):
    """Candidate entity mentions only; not claim attribution or sentiment."""
    text = title + " " + summary
    us_merck = re.search(r"\bMRK\b|\bMerck\s*(?:&|and)\s*Co\b|\bKeytruda\b|\bGardasil\b", text, re.I)
    other_merck = re.search(r"\bKGaA\b|\bDarmstadt\b|\bMerck\s+Group\b|\bEMD\s+Serono\b", text, re.I)
    if us_merck:
        match = "explicit"
    elif other_merck:
        match = None
    elif re.search(r"\bMerck\b", text, re.I):
        match = "ambiguous"
    else:
        match = None
    cramer = bool(re.search(r"\b(?:Jim\s+)?Cramer(?:['’]s)?\b", text, re.I))
    return match, cramer


def parse_feed(payload, source_id):
    if source_id not in SOURCES:
        raise NewsError("Unknown news source")
    if len(payload) > MAX_BYTES:
        raise NewsError("News feed exceeds the size limit")
    if source_id == "finnhub":
        return parse_finnhub(payload)
    try:
        root = ET.fromstring(payload, parser=ET.XMLParser(target=NoDoctype()))
    except ET.ParseError:
        raise NewsError("News source returned invalid XML") from None
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag == "rss":
        entries = root.findall("./channel/item")
    elif root.tag == atom + "feed":
        entries = root.findall(atom + "entry")
    else:
        raise NewsError("Expected an RSS or Atom feed")
    source = SOURCES[source_id]
    parsed, skipped = [], 0
    for entry in entries[:MAX_ITEMS]:
        is_atom = entry.tag == atom + "entry"
        prefix = atom if is_atom else ""

        def field(name):
            element = entry.find(prefix + name)
            return "" if element is None else "".join(element.itertext())

        title = plain_text(field("title"), 500)
        link = field("link")
        if is_atom:
            link = next((element.get("href", "") for element in entry.findall(atom + "link")
                         if element.get("rel", "alternate") == "alternate"), "")
        url = canonical_url(link, source) if link else None
        if not title or not url:
            skipped += 1
            continue
        summary = plain_text(field("summary" if is_atom else "description"), 1000)
        publisher = source["name"]
        if source_id == "google-business":
            # Google appends " - Publisher" to every title and repeats both as the description.
            publisher = plain_text(field("source"), 120) or publisher
            title, summary = title.removesuffix(" - " + publisher), ""
        published = field("published" if is_atom else "pubDate")
        mrk, cramer = classify_mentions(title, summary)
        parsed.append(dict(
            identity=sha256((source_id + "\n" + url).encode()).hexdigest(),
            source_id=source_id, source_name=publisher, feed_url=source["url"],
            url=url, title=title, summary=summary, published_at=published_time(published),
            mrk_match=mrk, cramer_mention=cramer,
        ))
    return parsed, skipped + max(0, len(entries) - MAX_ITEMS)


def parse_finnhub(payload):
    try:
        items = json.loads(payload)
    except ValueError:
        raise NewsError("Finnhub returned invalid JSON") from None
    if not isinstance(items, list):
        raise NewsError("Finnhub returned no list of news")
    source, parsed, skipped = SOURCES["finnhub"], [], 0
    for item in items[:MAX_ITEMS]:
        title = plain_text(str(item.get("headline") or ""), 500)
        link = str(item.get("url") or "")
        url = canonical_url(link, source) if link.startswith(("http://", "https://")) else None
        stamp = item.get("datetime")
        if not title or not url or not isinstance(stamp, (int, float)) or stamp <= 0:
            skipped += 1
            continue
        summary = plain_text(str(item.get("summary") or ""), 1000)
        mrk, cramer = classify_mentions(title, summary)
        parsed.append(dict(
            identity=sha256(("finnhub\n" + url).encode()).hexdigest(),
            source_id="finnhub", source_name=plain_text(str(item.get("source") or ""), 120) or source["name"],
            feed_url=source["url"], url=url, title=title, summary=summary,
            published_at=datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None),
            mrk_match=mrk, cramer_mention=cramer,
        ))
    return parsed, skipped + max(0, len(items) - MAX_ITEMS)


def finnhub_url(symbol=None):
    """Finnhub's market news, or one company's news since yesterday, with the app's key."""
    from flask import current_app
    token = current_app.config.get("FINNHUB_API_KEY")
    if not token:
        raise NewsError("No Finnhub key is configured")
    if symbol:
        today = datetime.now(timezone.utc).date()
        return "https://finnhub.io/api/v1/company-news?" + urlencode(
            {"symbol": symbol, "from": str(today - timedelta(days=1)), "to": str(today), "token": token})
    return SOURCES["finnhub"]["url"] + "&" + urlencode({"token": token})


def yahoo_url(tickers):
    return SOURCES["yahoo-finance"]["url"] + "&s=" + ",".join(tickers)


def fetch_feed(source_id, url=None):
    if source_id not in SOURCES:
        raise NewsError("Unknown news source")
    try:
        url = url or (finnhub_url() if source_id == "finnhub" else SOURCES[source_id]["url"])
        if source_id == "finnhub" and not finnhub_budget.take("news"):
            raise NewsError("Finnhub's budget for this minute is used up")
        with requests.get(url, timeout=(5, 20), stream=True,
                          allow_redirects=False, headers={"User-Agent": "QuantifyLocalNews/0.1", "Accept": "application/rss+xml, application/atom+xml, application/xml"}) as response:
            if response.status_code == 429 and source_id == "finnhub":
                finnhub_budget.refused("news")
            if response.status_code != 200:
                raise NewsError(f"News feed returned HTTP {response.status_code}")
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                payload.extend(chunk)
                if len(payload) > MAX_BYTES:
                    raise NewsError("News feed exceeds the size limit")
            return bytes(payload)
    except requests.RequestException:
        raise NewsError("News feed could not be reached") from None


def ingest_source(source_id, payload=None):
    rows, skipped = parse_feed(fetch_feed(source_id) if payload is None else payload, source_id)
    retrieved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    inserted = duplicates = 0
    try:
        known = {identity for (identity,) in db.session.query(NewsArticle.identity).filter(
            NewsArticle.identity.in_([row["identity"] for row in rows])).all()} if rows else set()
        # Google lists one story under several links; a publisher's title is stored once.
        stories = set(db.session.query(NewsArticle.source_name, NewsArticle.title).filter(
            NewsArticle.source_id == source_id,
            NewsArticle.title.in_([row["title"] for row in rows])).all()) if rows else set()
        for row in rows:
            story = (row["source_name"], row["title"])
            if row["identity"] in known or story in stories:
                duplicates += 1
                continue
            stories.add(story)
            # A unique identity also protects concurrent collectors.
            try:
                with db.session.begin_nested():
                    db.session.add(NewsArticle(**row, retrieved_at=retrieved_at,
                                               topic=classify(row["title"])["topic"]))
                    db.session.flush()
                inserted += 1
                known.add(row["identity"])
            except IntegrityError:
                if not NewsArticle.query.filter_by(identity=row["identity"]).first():
                    raise
                duplicates += 1
                known.add(row["identity"])
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return {"source": source_id, "inserted": inserted, "duplicates": duplicates, "skipped": skipped}


def serialize_article(row):
    return {
        "id": row.id, "source_id": row.source_id, "source": row.source_name,
        "feed_url": row.feed_url, "url": row.url, "title": row.title, "summary": row.summary,
        "published_at": iso(row.published_at), "retrieved_at": iso(row.retrieved_at),
        "topic": row.topic, "mrk_match": row.mrk_match, "cramer_mention": row.cramer_mention,
        "source_reliability": None, "claim_confidence": None,
        "market_relevance": None, "expected_impact": None,
    }


def register_commands(app):
    @app.cli.command("news-fetch")
    @click.option("--source", type=click.Choice(list(SOURCES)), multiple=True)
    def news_fetch(source):
        """Collect feed metadata once. No scheduler or full-article scraping."""
        failures = []
        for source_id in source or SOURCES:
            try:
                result = ingest_source(source_id)
                click.echo(f"{source_id}: {result['inserted']} new, {result['duplicates']} existing, {result['skipped']} skipped")
            except NewsError as exc:
                failures.append(source_id)
                click.echo(f"{source_id}: {exc}", err=True)
            except Exception:
                db.session.rollback()
                failures.append(source_id)
                click.echo(f"{source_id}: collection failed; no raw error details logged", err=True)
        if failures:
            raise click.ClickException("Collection failed for: " + ", ".join(failures))

    @app.cli.command("news-topics")
    def news_topics():
        """One-off: store the classifier's topic on saved articles that have none."""
        rows = NewsArticle.query.filter(NewsArticle.topic.is_(None)).all()
        for row in rows:
            row.topic = classify(row.title)["topic"]
        db.session.commit()
        click.echo(f"{sum(row.topic is not None for row in rows)} of {len(rows)} articles classified")
