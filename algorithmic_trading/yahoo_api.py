"""Hourly price bars from Yahoo's public chart endpoint. Free, no key."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
NY = ZoneInfo("America/New_York")


class YahooError(RuntimeError):
    pass


def hourly_bars(ticker, start, end):
    """Finished regular-session bars between two naive UTC times, oldest first.

    Each bar is stamped with its end, the moment its close was the price.
    Yahoo serves hourly bars for roughly the last two years only.
    """
    params = {"interval": "1h",
              "period1": int(start.replace(tzinfo=timezone.utc).timestamp()),
              "period2": int(end.replace(tzinfo=timezone.utc).timestamp())}
    try:
        response = requests.get(URL + ticker, params=params, timeout=25,
                                headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        result = response.json()["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        if result["meta"]["symbol"] != ticker:
            raise YahooError(f"Yahoo answered for a different symbol than {ticker}.")
    except requests.HTTPError:
        raise YahooError(f"Yahoo has no hourly price history for {ticker}.") from None
    except requests.RequestException:
        raise YahooError(f"Yahoo price history for {ticker} could not be reached.") from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise YahooError(f"Yahoo has no hourly price history for {ticker}.") from None
    bars = []
    for i, opened in enumerate(result.get("timestamp", [])):
        prices = [quote[key][i] for key in ("open", "high", "low", "close")]
        local = datetime.fromtimestamp(opened, NY)
        if local.minute != 30 or not 9 <= local.hour <= 15 or any(p is None or p <= 0 for p in prices):
            continue
        prices = [round(p, 4) for p in prices]  # Yahoo sends 32-bit floats: 358.42 arrives as 358.4200134
        # The 15:30 bar is half an hour long: the session closes at 16:00.
        closed = min(local + timedelta(hours=1), local.replace(hour=16, minute=0))
        closed = closed.astimezone(timezone.utc).replace(tzinfo=None)
        if closed <= end:
            bars.append({"timestamp": closed, "open": prices[0], "high": prices[1],
                         "low": prices[2], "close": prices[3], "volume": quote["volume"][i]})
    return bars


def minute_bars(ticker, start, end, minutes=5):
    """Regular-session bars of a few minutes between two epoch seconds, oldest first, as (end, close).

    Yahoo keeps five-minute bars for about sixty days. Each bar is stamped with its end.
    """
    try:
        response = requests.get(URL + ticker, params={"interval": f"{minutes}m", "period1": start, "period2": end},
                                timeout=25, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        result = response.json()["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
    except requests.RequestException:
        raise YahooError(f"Yahoo minute prices for {ticker} could not be reached.") from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise YahooError(f"Yahoo has no minute prices for {ticker}.") from None
    bars = []
    for opened, close in zip(result.get("timestamp", []), closes):
        local = datetime.fromtimestamp(opened, NY)
        if close and close > 0 and 570 <= local.hour * 60 + local.minute < 960 and opened + minutes * 60 <= end:
            bars.append((opened + minutes * 60, round(close, 4)))
    return bars
