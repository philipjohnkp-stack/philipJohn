from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

LOGGER = logging.getLogger(__name__)
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d"
SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9^=.\-]{1,15}$")
MAX_SYMBOLS = 3
MAX_RESPONSE_BYTES = 1_000_000
TIMEOUT_SECONDS = 8


def valid_symbols(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    symbols: list[str] = []
    for item in value:
        if isinstance(item, str) and SYMBOL_PATTERN.fullmatch(item.strip()):
            symbol = item.strip().upper()
            if symbol not in symbols:
                symbols.append(symbol)
    return symbols[:MAX_SYMBOLS]


def _number(value: Any) -> float | None:
    return round(float(value), 4) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def fetch_quote(symbol: str) -> dict[str, Any] | None:
    if not SYMBOL_PATTERN.fullmatch(symbol):
        return None
    request = Request(
        CHART_URL.format(symbol=quote(symbol, safe="")),
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # fixed https host
            payload = json.loads(response.read(MAX_RESPONSE_BYTES))
        result = payload["chart"]["result"][0]
        meta = result["meta"]
        timestamps = result.get("timestamp") or []
        closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    except (URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError):
        LOGGER.warning("Live quote lookup failed for %s", symbol)
        return None

    price = _number(meta.get("regularMarketPrice"))
    if price is None:
        return None
    history = [
        {"date": datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d"), "close": round(close, 4)}
        for stamp, close in zip(timestamps, closes)
        if isinstance(stamp, (int, float)) and isinstance(close, (int, float))
    ][-10:]
    updated = meta.get("regularMarketTime")
    return {
        "symbol": symbol,
        "name": meta.get("shortName") or meta.get("longName") or symbol,
        "currency": meta.get("currency"),
        "price": price,
        "change_percent_today": _number(meta.get("regularMarketChangePercent")),
        "previous_close": _number(meta.get("chartPreviousClose") or meta.get("previousClose")),
        "day_high": _number(meta.get("regularMarketDayHigh")),
        "day_low": _number(meta.get("regularMarketDayLow")),
        "week52_high": _number(meta.get("fiftyTwoWeekHigh")),
        "week52_low": _number(meta.get("fiftyTwoWeekLow")),
        "as_of_utc": (
            datetime.fromtimestamp(updated, timezone.utc).strftime("%Y-%m-%d %H:%M")
            if isinstance(updated, (int, float)) else None
        ),
        "recent_daily_closes": history,
        "source": "Yahoo Finance",
    }


def fetch_quotes(symbols: list[str]) -> list[dict[str, Any]]:
    quotes = (fetch_quote(symbol) for symbol in symbols[:MAX_SYMBOLS])
    return [quote_data for quote_data in quotes if quote_data]
