"""
news_view.py
Stories for the news views, read-only. Copies of one headline from several feeds become one story, every
outlet goes by one name, and a Quantitator ledger's reads of the story come along with it. Nothing here
changes what is collected or how the engine reads it: each copy keeps its own article id.
"""
import re
from datetime import datetime

# Outlet names as the feeds spell them, each mapped to one name. Names not listed are kept as they are.
OUTLETS = {
    "Yahoo": "Yahoo Finance", "Yahoo! Finance Canada": "Yahoo Finance", "Yahoo Finance UK": "Yahoo Finance",
    "Yahoo Finance Australia": "Yahoo Finance", "Yahoo Finance Singapore": "Yahoo Finance",
    "SeekingAlpha": "Seeking Alpha", "CNBC — Top News": "CNBC", "Bloomberg.com": "Bloomberg",
    "BBC News — Business": "BBC", "AP News": "AP", "AFP.com": "AFP", "WSJ": "Wall Street Journal",
    "DowJones": "Dow Jones", "The Motley Fool": "Motley Fool", "Zacks Investment Research": "Zacks",
    "Barchart.com": "Barchart", "Investor's Business Daily": "IBD", "US News Money": "U.S. News & World Report",
}
# Wire services and the main financial press first, then market sites. Everything else (local papers, sports,
# blogs that reach the Google feed) is "other", which the default view leaves out.
WIRE = {"Reuters", "Bloomberg", "AP", "AFP", "Dow Jones", "Wall Street Journal", "Financial Times", "CNBC",
        "Barron's", "MarketWatch", "Federal Reserve", "BBC", "Nikkei Asia", "The Economist"}
MARKET = {"Yahoo Finance", "Seeking Alpha", "Benzinga", "Motley Fool", "Nasdaq", "Zacks", "IBD", "Morningstar",
          "TheStreet", "Kiplinger", "Investing.com", "Barchart", "ChartMill", "Fintel", "24/7 Wall St.", "Trefis",
          "Moomoo", "TipRanks", "MarketBeat", "InvestorPlace", "Forbes", "Fortune", "Business Insider",
          "Fox Business", "ETF Trends", "ETF Database", "Schaeffer's Investment Research", "RealMoney Pro",
          "TradingView", "Stockopedia", "Kitco", "Rigzone", "Mining.com", "FactSet Insight", "CME Group",
          "Finimize", "Opening Bell Daily", "Semafor", "Axios", "Finnhub", "U.S. News & World Report"}
SAME_STORY = 86400  # seconds: a headline that comes back more than a day after its copies is a new story


def outlet(name):
    name = (name or "").strip()
    return OUTLETS.get(name, name)


def tier(name):
    """"wire", "market" or "other" for an outlet's one name."""
    return "wire" if name in WIRE else "market" if name in MARKET else "other"


def raw_names():
    """Every spelling of a wire or market outlet, for a filter in SQL."""
    named = WIRE | MARKET
    return sorted(named | {raw for raw, name in OUTLETS.items() if name in named})


def story_key(title):
    """Copies of one headline share a key: case, quotes and punctuation don't count."""
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def seconds(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else None


def page(articles, times, limit, full):
    """The newest articles that make `limit` stories, and the time the next page starts before. A page only ends
    where the time changes, so the next page, which starts strictly before it, skips no article and repeats none.
    times[i] is the clock the query paged on for articles[i]; full says the query had more rows to give."""
    keys, end = set(), len(articles)
    for i, a in enumerate(articles):
        key = story_key(a["title"])
        if key not in keys and len(keys) == limit:
            end = i
            break
        keys.add(key)
    while 0 < end < len(articles) and times[end] == times[end - 1]:
        end += 1  # finish the second the page ended in
    if end == len(articles) and full:
        while end > 0 and times[end - 1] == times[-1]:
            end -= 1  # the last second read may go on past what was read
        end = end or len(articles)
    more = end < len(articles) or full
    return articles[:end], times[end - 1] if more and end else None


def group(articles, reads=None):
    """articles: serialized rows, newest first. Returns stories, newest first by when the story broke.
    reads maps an article id to the ledger's reads of it. A story keeps one read per ticker: the strongest, and
    on a tie the one the engine acted on."""
    stories, current = [], {}
    for a in articles:
        key = story_key(a["title"])
        if not key:
            continue
        when = seconds(a["published_at"] or a["retrieved_at"])
        story = current.get(key)
        if story is None or (when is not None and story["oldest"] is not None and story["oldest"] - when > SAME_STORY):
            story = current[key] = {"key": key, "copies": [], "oldest": when}
            stories.append(story)
        story["copies"].append(a)
        if when is not None:
            story["oldest"] = when if story["oldest"] is None else min(story["oldest"], when)
    result = []
    for story in stories:
        copies = sorted(story["copies"], key=lambda a: (a["published_at"] or a["retrieved_at"] or "", str(a["id"])))
        lead = copies[0]
        seen, outlets = set(), []
        for a in copies:
            name = outlet(a["source"])
            if name not in seen:
                seen.add(name)
                outlets.append({"name": name, "tier": tier(name), "url": a["url"], "published_at": a["published_at"],
                                "article_id": a["id"]})
        best = {}
        for a in copies:
            for r in (reads or {}).get(a["id"], ()):
                kept = best.get(r["ticker"])
                if kept is None or ((r["strength"] or 0), r["acted"]) > ((kept["strength"] or 0), kept["acted"]):
                    best[r["ticker"]] = r
        day = (lead["published_at"] or lead["retrieved_at"] or "")[:10]
        result.append({
            "key": f"{story['key']}|{day}", "title": lead["title"], "url": lead["url"],
            "published_at": lead["published_at"],
            "retrieved_at": min((a["retrieved_at"] for a in copies if a["retrieved_at"]), default=None),
            "summary": max((a["summary"] or "" for a in copies), key=len),
            "topic": lead["topic"], "outlets": outlets, "copies": len(copies),
            "article_ids": [a["id"] for a in copies],
            "reads": sorted(best.values(), key=lambda r: (-(r["strength"] or 0), r["ticker"])),
        })
    result.sort(key=lambda s: s["published_at"] or s["retrieved_at"] or "", reverse=True)
    return result
