"""台灣期貨交易所（TAIFEX）選擇權 Put/Call Ratio 官方公開資料擷取模組（免 API Key）。

資料來源：
- https://www.taifex.com.tw/cht/3/pcRatioDown
  回傳 Big5/CP950 編碼 CSV，包含每日台指選擇權（TXO）賣權／買權成交量、未平倉量與 Put/Call Ratio (%)。
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import requests

TAIFEX_PC_RATIO_URL = "https://www.taifex.com.tw/cht/3/pcRatioDown"
DEFAULT_TIMEOUT_SEC = 12
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TMFTradingAgent/1.0)",
}


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(raw: Any) -> Optional[int]:
    val = _parse_float(raw)
    return int(round(val)) if val is not None else None


def fetch_taifex_pc_ratio_history(
    lookback_days: int = 30,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> List[Dict[str, Any]]:
    """擷取指定天數內之 TAIFEX 臺指選擇權 Put/Call Ratio 歷史日資料（自動依 28 天分段避開期交所單次查詢上限，由舊到新排序）。"""
    now_dt = datetime.now()
    start_dt = now_dt - timedelta(days=lookback_days)
    session = requests.Session()
    by_date: Dict[str, Dict[str, Any]] = {}

    chunk_end = now_dt
    while chunk_end >= start_dt:
        chunk_start = max(start_dt, chunk_end - timedelta(days=27))
        resp = session.get(
            TAIFEX_PC_RATIO_URL,
            params={
                "queryStartDate": chunk_start.strftime("%Y/%m/%d"),
                "queryEndDate": chunk_end.strftime("%Y/%m/%d"),
            },
            headers=DEFAULT_HEADERS,
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        text = resp.content.decode("cp950", errors="replace")

        reader = csv.reader(io.StringIO(text))
        for row in reader:
            if not row or len(row) < 7:
                continue
            raw_date = row[0].strip()
            if not raw_date or not raw_date[0].isdigit():
                continue
            iso_date = raw_date.replace("/", "-")
            pc_vol_ratio = _parse_float(row[3])
            pc_oi_ratio = _parse_float(row[6])
            if pc_oi_ratio is None:
                continue
            by_date[iso_date] = {
                "date": iso_date,
                "data_as_of": f"{iso_date}T15:00:00",
                "put_volume": _parse_int(row[1]),
                "call_volume": _parse_int(row[2]),
                "pc_volume_ratio_pct": pc_vol_ratio,
                "put_oi": _parse_int(row[4]),
                "call_oi": _parse_int(row[5]),
                "pc_oi_ratio_pct": pc_oi_ratio,
            }
        chunk_end = chunk_start - timedelta(days=1)

    return [by_date[d] for d in sorted(by_date.keys())]


def fetch_taifex_pc_ratio_snapshot(
    lookback_days: int = 14,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """擷取最新交易日 TAIFEX 選擇權 Put/Call Ratio 快照與前日變化。"""
    fetched_at = datetime.now().isoformat(timespec="seconds")
    history = fetch_taifex_pc_ratio_history(lookback_days=lookback_days, timeout_sec=timeout_sec)
    if not history:
        return {
            "source": "TAIFEX pcRatioDown",
            "fetched_at": fetched_at,
            "latest": None,
            "error": "No valid TAIFEX Put/Call Ratio rows returned",
        }

    latest = dict(history[-1])
    prev = history[-2] if len(history) >= 2 else None
    oi_ratio = latest.get("pc_oi_ratio_pct")
    if prev and oi_ratio is not None and prev.get("pc_oi_ratio_pct") is not None:
        latest["prev_date"] = prev["date"]
        latest["pc_oi_ratio_change_pct"] = round(oi_ratio - prev["pc_oi_ratio_pct"], 2)
    else:
        latest["prev_date"] = None
        latest["pc_oi_ratio_change_pct"] = None

    if oi_ratio is None:
        regime = "UNKNOWN"
    elif oi_ratio >= 110.0:
        regime = "BULLISH_SUPPORT"
    elif oi_ratio <= 80.0:
        regime = "BEARISH_PRESSURE"
    else:
        regime = "NEUTRAL"

    latest["regime"] = regime
    return {
        "source": "TAIFEX 官方選擇權 Put/Call Ratio (pcRatioDown)",
        "fetched_at": fetched_at,
        "latest": latest,
        "recent_5d": history[-5:],
    }


if __name__ == "__main__":
    import json

    print(json.dumps(fetch_taifex_pc_ratio_snapshot(), ensure_ascii=False, indent=2))
