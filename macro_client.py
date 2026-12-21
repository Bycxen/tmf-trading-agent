"""免費美股與總經隔夜指標擷取模組（Yahoo Finance v8 公開圖表端點，免 API Key）。

提供 `macro_agent` 跨市場隔夜方向判讀所需之公開行情：
- ^SOX（費城半導體指數）
- TSM（台積電 ADR）
- ^IXIC（那斯達克綜合指數）
- ^GSPC（標普 500 指數）
- ^TNX（美國 10 年期公債殖利率，% 報價）
- DX-Y.NYB（美元指數 DXY）
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

YAHOO_CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
DEFAULT_TIMEOUT_SEC = 12
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TMFTradingAgent/1.0)",
    "Accept": "application/json",
}

DEFAULT_MACRO_SYMBOLS: List[Tuple[str, str]] = [
    ("^SOX", "費城半導體指數 (SOX)"),
    ("TSM", "台積電 ADR (TSM)"),
    ("^IXIC", "那斯達克綜合指數 (NASDAQ)"),
    ("^GSPC", "標普 500 指數 (S&P 500)"),
    ("^TNX", "美國 10 年期公債殖利率 (US10Y %)"),
    ("DX-Y.NYB", "美元指數 (DXY)"),
]


def _fetch_single_symbol(
    session: requests.Session,
    symbol: str,
    label: str,
    *,
    range_str: str = "10d",
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    url = f"{YAHOO_CHART_BASE}/{quote(symbol, safe='')}"
    resp = session.get(
        url,
        params={"range": range_str, "interval": "1d"},
        headers=DEFAULT_HEADERS,
        timeout=timeout_sec,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        err = (payload.get("chart") or {}).get("error")
        raise RuntimeError(f"Yahoo chart empty for {symbol}: {err}")

    item = results[0]
    meta = item.get("meta") or {}
    timestamps = item.get("timestamp") or []
    quote_block = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote_block.get("close") or []
    highs = quote_block.get("high") or []
    lows = quote_block.get("low") or []

    valid_bars: List[Dict[str, Any]] = []
    for idx, ts in enumerate(timestamps):
        c = closes[idx] if idx < len(closes) else None
        if c is None:
            continue
        dt_utc = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        valid_bars.append({
            "date": dt_utc.strftime("%Y-%m-%d"),
            "close": round(float(c), 4),
            "high": round(float(highs[idx]), 4) if idx < len(highs) and highs[idx] is not None else None,
            "low": round(float(lows[idx]), 4) if idx < len(lows) and lows[idx] is not None else None,
        })

    if not valid_bars:
        raise RuntimeError(f"No valid daily bars for {symbol}")

    latest = valid_bars[-1]
    prev_close: Optional[float] = None
    if len(valid_bars) >= 2:
        prev_close = valid_bars[-2]["close"]
    elif meta.get("chartPreviousClose") is not None:
        prev_close = round(float(meta["chartPreviousClose"]), 4)

    change: Optional[float] = None
    change_pct: Optional[float] = None
    if prev_close is not None and prev_close != 0:
        change = round(latest["close"] - prev_close, 4)
        change_pct = round((change / prev_close) * 100.0, 2)

    return {
        "symbol": symbol,
        "label": label,
        "date": latest["date"],
        "data_as_of": f"{latest['date']}T16:00:00-05:00",
        "close": latest["close"],
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "high": latest["high"],
        "low": latest["low"],
        "currency": meta.get("currency"),
    }


def fetch_us_macro_snapshot(
    symbols: Optional[List[Tuple[str, str]]] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """擷取美股半導體／權值 ADR／美債殖利率／美元指數最新收盤快照。"""
    fetched_at = datetime.now().isoformat(timespec="seconds")
    targets = symbols or DEFAULT_MACRO_SYMBOLS
    session = requests.Session()
    quotes: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []

    for sym, label in targets:
        try:
            quotes[sym] = _fetch_single_symbol(session, sym, label, timeout_sec=timeout_sec)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Yahoo({sym}): {exc}")

    return {
        "source": "Yahoo Finance v8 public chart API",
        "fetched_at": fetched_at,
        "quotes": quotes,
        "errors": errors,
    }


if __name__ == "__main__":
    import json

    snap = fetch_us_macro_snapshot()
    print(json.dumps(snap, ensure_ascii=False, indent=2))
