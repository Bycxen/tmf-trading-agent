"""FinMind API v4 免費台股與台指期貨資料擷取模組（純 requests，免額外安裝套件）。

免費額度說明：
- 未帶 Token：每小時 300 次請求。
- 申請免費帳號並於 .env 設定 FINMIND_API_TOKEN：每小時 600 次請求。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

FINMIND_ENDPOINT = "https://api.finmindtrade.com/api/v4/data"
DEFAULT_TIMEOUT_SEC = 15


def load_local_env(env_path: Optional[Path] = None) -> Dict[str, str]:
    """輕量級 .env 讀取器（不覆蓋既有系統環境變數，且不印出任何密鑰）。"""
    path = env_path or (Path(__file__).resolve().parent / ".env")
    loaded: Dict[str, str] = {}
    if not path.exists():
        return loaded

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and val:
            os.environ.setdefault(key, val)
            loaded[key] = "***"
    return loaded


class FinMindClient:
    """FinMind REST API v4 精簡客戶端。"""

    def __init__(self, token: Optional[str] = None, timeout_sec: int = DEFAULT_TIMEOUT_SEC) -> None:
        load_local_env()
        self.token = token or os.environ.get("FINMIND_API_TOKEN", "").strip()
        self.timeout_sec = timeout_sec
        self.session = requests.Session()

    def query(
        self,
        dataset: str,
        *,
        data_id: str = "",
        start_date: str,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, str] = {
            "dataset": dataset,
            "start_date": start_date,
        }
        if data_id:
            params["data_id"] = data_id
        if end_date:
            params["end_date"] = end_date
        if self.token:
            params["token"] = self.token

        resp = self.session.get(FINMIND_ENDPOINT, params=params, timeout=self.timeout_sec)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != 200:
            raise RuntimeError(f"FinMind {dataset}({data_id}) 回傳異常: {payload.get('msg')}")
        data = payload.get("data", [])
        return data if isinstance(data, list) else []


def _pick_front_month_futures(rows: List[Dict[str, Any]], session_filter: str = "position") -> Optional[Dict[str, Any]]:
    """從 FinMind 期貨日資料中選出最新交易日、成交量最大的近月契約（排除價差單）。"""
    if not rows:
        return None
    dates = sorted({r.get("date", "") for r in rows if r.get("date")})
    if not dates:
        return None
    latest_date = dates[-1]
    candidates = [
        r for r in rows
        if r.get("date") == latest_date
        and "/" not in str(r.get("contract_date", ""))
        and (not session_filter or r.get("trading_session") == session_filter)
    ]
    if not candidates:
        candidates = [
            r for r in rows
            if r.get("date") == latest_date and "/" not in str(r.get("contract_date", ""))
        ]
    if not candidates:
        return None
    return max(candidates, key=lambda r: float(r.get("volume", 0) or 0))


def _compute_futures_technicals(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """依日盤近月最高量契約計算 MA5、MA20、ATR14 與波動率狀態（無未來函數）。"""
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r.get("trading_session") != "position":
            continue
        if "/" in str(r.get("contract_date", "")):
            continue
        d = r.get("date")
        if d:
            by_date.setdefault(d, []).append(r)

    bars: List[Dict[str, float]] = []
    for d in sorted(by_date.keys()):
        best = max(by_date[d], key=lambda x: float(x.get("volume") or 0))
        if best.get("close") is None or best.get("max") is None or best.get("min") is None:
            continue
        bars.append({
            "date": d,
            "high": float(best["max"]),
            "low": float(best["min"]),
            "close": float(best["close"]),
        })

    if not bars:
        return {}

    closes = [b["close"] for b in bars]
    trs: List[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            tr = b["high"] - b["low"]
        else:
            prev_c = bars[i - 1]["close"]
            tr = max(b["high"] - b["low"], abs(b["high"] - prev_c), abs(b["low"] - prev_c))
        trs.append(tr)

    latest_close = closes[-1]
    ma5 = round(sum(closes[-5:]) / 5.0, 2) if len(closes) >= 5 else None
    ma20 = round(sum(closes[-20:]) / 20.0, 2) if len(closes) >= 20 else None
    atr14 = round(sum(trs[-14:]) / 14.0, 2) if len(trs) >= 14 else None

    if atr14 is None:
        vol_regime = "UNKNOWN"
    elif atr14 >= 650.0:
        vol_regime = "HIGH"
    elif atr14 >= 450.0:
        vol_regime = "ELEVATED"
    else:
        vol_regime = "NORMAL"

    return {
        "latest_date": bars[-1]["date"],
        "bars_count": len(bars),
        "close": latest_close,
        "ma5": ma5,
        "ma20": ma20,
        "atr14": atr14,
        "close_vs_ma5_pts": round(latest_close - ma5, 2) if ma5 is not None else None,
        "close_vs_ma20_pts": round(latest_close - ma20, 2) if ma20 is not None else None,
        "volatility_regime": vol_regime,
    }


def _summarize_futures_institutional(rows: List[Dict[str, Any]], fetched_at: str) -> Dict[str, Any]:
    """整理最新交易日三大法人期貨未平倉（同步並列外資、投信、自營商與前日變化）。"""
    if not rows:
        return {}
    dates = sorted({r.get("date", "") for r in rows if r.get("date")})
    if not dates:
        return {}
    latest_date = dates[-1]
    prev_date = dates[-2] if len(dates) >= 2 else None

    def _by_role(target_date: str) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if r.get("date") != target_date:
                continue
            role = str(r.get("institutional_investors") or r.get("identity_type") or r.get("name") or "unknown")
            out[role] = {
                "long_open_interest": r.get("long_open_interest_balance_volume"),
                "short_open_interest": r.get("short_open_interest_balance_volume"),
                "net_open_interest": (
                    (r.get("long_open_interest_balance_volume") or 0)
                    - (r.get("short_open_interest_balance_volume") or 0)
                ),
                "long_deal_volume": r.get("long_deal_volume"),
                "short_deal_volume": r.get("short_deal_volume"),
            }
        return out

    latest_roles = _by_role(latest_date)
    prev_roles = _by_role(prev_date) if prev_date else {}
    for role, vals in latest_roles.items():
        if role in prev_roles:
            vals["net_oi_change"] = vals["net_open_interest"] - prev_roles[role]["net_open_interest"]

    return {
        "date": latest_date,
        "prev_date": prev_date,
        "data_as_of": f"{latest_date}T15:00:00",
        "fetched_at": fetched_at,
        "contract_scope": "TX 全月份合計（期交所三大法人期貨未平倉）",
        "institutions": latest_roles,
    }


def _summarize_spot_institutional(rows: List[Dict[str, Any]], fetched_at: str) -> Dict[str, Any]:
    """整理最新交易日全市場現貨三大法人買賣超金額（單位：新台幣元與億元）。"""
    if not rows:
        return {}
    dates = sorted({r.get("date", "") for r in rows if r.get("date")})
    if not dates:
        return {}
    latest_date = dates[-1]
    by_inv: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r.get("date") != latest_date:
            continue
        name = str(r.get("name") or "unknown")
        buy = int(r.get("buy") or 0)
        sell = int(r.get("sell") or 0)
        net = buy - sell
        by_inv[name] = {
            "buy_twd": buy,
            "sell_twd": sell,
            "net_twd": net,
            "net_billion_twd": round(net / 1e8, 2),
        }
    return {
        "date": latest_date,
        "data_as_of": f"{latest_date}T15:00:00",
        "fetched_at": fetched_at,
        "market_scope": "TWSE 全市場現貨三大法人買賣超",
        "investors": by_inv,
    }


def fetch_live_market_snapshot(
    lookback_days: int = 45,
    leader_stocks: Optional[List[str]] = None,
    include_macro: bool = True,
) -> Dict[str, Any]:
    """擷取台指期(TX/TMF)含均線與 ATR14、三大法人未平倉、權值股與美股總經最新快照。"""
    client = FinMindClient()
    now_dt = datetime.now()
    start_date = (now_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    end_date = now_dt.strftime("%Y-%m-%d")
    leaders = leader_stocks or ["2330", "2454", "2308"]

    snapshot: Dict[str, Any] = {
        "fetched_at": now_dt.isoformat(timespec="seconds"),
        "start_date": start_date,
        "end_date": end_date,
        "token_configured": bool(client.token),
        "futures": {},
        "futures_institutional": {},
        "spot_institutional": {},
        "options_pc_ratio": {},
        "leaders": {},
        "us_macro": {},
        "errors": [],
    }

    # 1. 期貨日／夜盤行情（同時查 TMF 與 TX，並明確標註日夜盤實際時序）
    for fut_id in ("TMF", "TX"):
        try:
            rows = client.query("TaiwanFuturesDaily", data_id=fut_id, start_date=start_date, end_date=end_date)
            day_row = _pick_front_month_futures(rows, session_filter="position")
            night_row = _pick_front_month_futures(rows, session_filter="after_market")
            if day_row:
                day_row = {**day_row, "data_as_of": f"{day_row.get('date')}T13:45:00"}
            if night_row:
                night_row = {
                    **night_row,
                    "data_as_of": f"{night_row.get('date')}T05:00:00",
                    "session_order_note": "同交易日之 after_market 為前一交易日 15:00~05:00 夜盤，早於同日 day_session",
                }
            snapshot["futures"][fut_id] = {
                "day_session": day_row,
                "after_market": night_row,
                "technicals": _compute_futures_technicals(rows),
                "row_count": len(rows),
            }
        except Exception as exc:  # noqa: BLE001
            snapshot["errors"].append(f"TaiwanFuturesDaily({fut_id}): {exc}")

    # 2. 三大法人期貨未平倉（TX 全月份合計 + 前日變化）
    try:
        inst_rows = client.query(
            "TaiwanFuturesInstitutionalInvestors",
            data_id="TX",
            start_date=start_date,
            end_date=end_date,
        )
        snapshot["futures_institutional"] = _summarize_futures_institutional(inst_rows, snapshot["fetched_at"])
    except Exception as exc:  # noqa: BLE001
        snapshot["errors"].append(f"TaiwanFuturesInstitutionalInvestors(TX): {exc}")

    # 3. 全市場現貨三大法人買賣超金額
    try:
        spot_rows = client.query(
            "TaiwanStockTotalInstitutionalInvestors",
            data_id="",
            start_date=start_date,
            end_date=end_date,
        )
        snapshot["spot_institutional"] = _summarize_spot_institutional(spot_rows, snapshot["fetched_at"])
    except Exception as exc:  # noqa: BLE001
        snapshot["errors"].append(f"TaiwanStockTotalInstitutionalInvestors: {exc}")

    # 4. 權值股收盤價與外資／投信買賣超（三檔皆抓，並分別標註 data_as_of）
    for stock_id in leaders:
        entry: Dict[str, Any] = {}
        try:
            price_rows = client.query("TaiwanStockPrice", data_id=stock_id, start_date=start_date, end_date=end_date)
            if price_rows:
                latest = sorted(price_rows, key=lambda r: r.get("date", ""))[-1]
                entry["price"] = {
                    "date": latest.get("date"),
                    "data_as_of": f"{latest.get('date')}T13:30:00",
                    "open": latest.get("open"),
                    "max": latest.get("max"),
                    "min": latest.get("min"),
                    "close": latest.get("close"),
                    "spread": latest.get("spread"),
                    "trading_volume": latest.get("Trading_Volume"),
                }
        except Exception as exc:  # noqa: BLE001
            snapshot["errors"].append(f"TaiwanStockPrice({stock_id}): {exc}")

        try:
            flow_rows = client.query(
                "TaiwanStockInstitutionalInvestorsBuySell",
                data_id=stock_id,
                start_date=start_date,
                end_date=end_date,
            )
            if flow_rows:
                latest_date = sorted({r.get("date", "") for r in flow_rows if r.get("date")})[-1]
                by_inv = {}
                for r in flow_rows:
                    if r.get("date") == latest_date:
                        name = str(r.get("name", "unknown"))
                        by_inv[name] = {
                            "buy": r.get("buy"),
                            "sell": r.get("sell"),
                            "net_shares": (r.get("buy") or 0) - (r.get("sell") or 0),
                        }
                entry["institutional_flow"] = {
                    "date": latest_date,
                    "data_as_of": f"{latest_date}T15:00:00",
                    "investors": by_inv,
                }
        except Exception as exc:  # noqa: BLE001
            snapshot["errors"].append(f"TaiwanStockInstitutionalInvestorsBuySell({stock_id}): {exc}")

        snapshot["leaders"][stock_id] = entry

    # 5. 免費美股與總經隔夜指標（供 macro_agent 獨立判讀）
    if include_macro:
        try:
            from macro_client import fetch_us_macro_snapshot

            snapshot["us_macro"] = fetch_us_macro_snapshot()
        except Exception as exc:  # noqa: BLE001
            snapshot["errors"].append(f"USMacro: {exc}")

    # 6. 台灣期交所（TAIFEX）官方選擇權 Put/Call Ratio（免 API Key，供 flow_tech_agent 判讀）
    try:
        from taifex_client import fetch_taifex_pc_ratio_snapshot

        snapshot["options_pc_ratio"] = fetch_taifex_pc_ratio_snapshot()
    except Exception as exc:  # noqa: BLE001
        snapshot["errors"].append(f"TAIFEX_PCRatio: {exc}")

    return snapshot
