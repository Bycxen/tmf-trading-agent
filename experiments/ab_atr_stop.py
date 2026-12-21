"""Exp-02: 真實微台 (TMF) 日盤歷史 A/B 實驗 — 固定停損 vs ATR14 動態停損與波動率濾網。

目的：
  使用 FinMind 真實微台（TMF）近 120 日之日盤近月 OHLC 資料，在嚴格遵守 NT$100,000 資金上限、
  最多 1 口、含雙邊手續費（NT$12/邊）、期交稅（0.00002/邊）與滑價（4 點）之條件下，
  比較三組策略的真實淨損益、勝率、最大回撤（MDD）、獲利因子與最低保證金維持率：
    - Strategy A (Baseline): 固定 200 點停損 / 350 點停利（R:R = 1.75）
    - Strategy B (ATR14 + 高波動濾網): 停損 = clamp(0.40 * ATR14, 120, 240)，停利 = 1.8 * 停損，
      當 ATR14 > 650 點且當日振幅 > 1.2 * ATR14 時跳過新進場（避開極端雙巴盤）
    - Strategy C (ATR14 + 濾網 + 保本移動停損): 同 B，且浮盈達 1.0 * 停損時將停損移至進場價 + 20 點保本
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import RISK_LIMITS, TMF_SPEC  # noqa: E402
from finmind_client import FinMindClient  # noqa: E402


@dataclass
class DailyBar:
    date: str
    contract_date: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    ma5: Optional[float] = None
    ma20: Optional[float] = None
    atr14: Optional[float] = None


def load_tmf_day_bars(lookback_days: int = 120) -> List[DailyBar]:
    client = FinMindClient()
    now_dt = datetime.now()
    start_date = (now_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    end_date = now_dt.strftime("%Y-%m-%d")
    rows = client.query("TaiwanFuturesDaily", data_id="TMF", start_date=start_date, end_date=end_date)

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r.get("trading_session") != "position":
            continue
        if "/" in str(r.get("contract_date", "")):
            continue
        d = r.get("date")
        if not d:
            continue
        by_date.setdefault(d, []).append(r)

    bars: List[DailyBar] = []
    for d in sorted(by_date.keys()):
        best = max(by_date[d], key=lambda x: float(x.get("volume") or 0))
        if not best.get("close") or not best.get("open"):
            continue
        bars.append(
            DailyBar(
                date=d,
                contract_date=str(best.get("contract_date", "")),
                open=float(best["open"]),
                high=float(best["max"]),
                low=float(best["min"]),
                close=float(best["close"]),
                volume=float(best.get("volume") or 0),
            )
        )

    # 計算無未來函數之 MA5、MA20、ATR14
    trs: List[float] = []
    for i, bar in enumerate(bars):
        if i == 0:
            tr = bar.high - bar.low
        else:
            prev_c = bars[i - 1].close
            tr = max(bar.high - bar.low, abs(bar.high - prev_c), abs(bar.low - prev_c))
        trs.append(tr)
        if i >= 4:
            bar.ma5 = round(sum(b.close for b in bars[i - 4 : i + 1]) / 5.0, 2)
        if i >= 19:
            bar.ma20 = round(sum(b.close for b in bars[i - 19 : i + 1]) / 20.0, 2)
        if i >= 13:
            bar.atr14 = round(sum(trs[i - 13 : i + 1]) / 14.0, 2)
    return bars


def _round_trip_cost(entry_price: float, exit_price: float, slippage_pts: float = 4.0) -> float:
    comm = TMF_SPEC.commission_per_side_twd * 2.0
    tax = (entry_price + exit_price) * TMF_SPEC.point_value_twd * TMF_SPEC.tax_rate
    slip = slippage_pts * TMF_SPEC.point_value_twd
    return comm + tax + slip


def run_variant(bars: List[DailyBar], variant: str) -> Dict[str, Any]:
    equity = RISK_LIMITS.initial_capital_twd
    peak_equity = equity
    max_dd_pct = 0.0
    min_maint_ratio = 999.0
    margin_calls = 0

    pos_entry: Optional[float] = None
    pos_stop: Optional[float] = None
    pos_target: Optional[float] = None
    pos_init_risk_pts: float = 0.0
    pos_entry_date: str = ""
    breakeven_armed = False

    trades: List[Dict[str, Any]] = []
    skipped_high_vol = 0

    for i in range(20, len(bars)):
        prev = bars[i - 1]
        bar = bars[i]

        # 1. 若有持倉，先依當日日盤高低價保守盯市（先判停損，再判停利）
        if pos_entry is not None and pos_stop is not None and pos_target is not None:
            worst_unrealized = (bar.low - pos_entry) * TMF_SPEC.point_value_twd
            intraday_equity = equity + worst_unrealized
            maint_ratio = (intraday_equity / TMF_SPEC.maintenance_margin_twd) * 100.0
            min_maint_ratio = min(min_maint_ratio, maint_ratio)
            if maint_ratio < 100.0:
                margin_calls += 1

            exit_price: Optional[float] = None
            exit_reason = ""
            if bar.low <= pos_stop:
                exit_price = min(bar.open, pos_stop)
                exit_reason = "STOP_LOSS" if not breakeven_armed else "BREAKEVEN_STOP"
            elif bar.high >= pos_target:
                exit_price = max(bar.open, pos_target)
                exit_reason = "TAKE_PROFIT"
            elif variant == "C" and not breakeven_armed and (bar.high - pos_entry) >= pos_init_risk_pts:
                pos_stop = pos_entry + 20.0
                breakeven_armed = True

            if exit_price is not None:
                gross = (exit_price - pos_entry) * TMF_SPEC.point_value_twd
                cost = _round_trip_cost(pos_entry, exit_price)
                net = round(gross - cost, 1)
                equity = round(equity + net, 1)
                peak_equity = max(peak_equity, equity)
                dd_pct = ((peak_equity - equity) / peak_equity) * 100.0 if peak_equity > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd_pct)
                trades.append({
                    "entry_date": pos_entry_date,
                    "exit_date": bar.date,
                    "entry": pos_entry,
                    "exit": exit_price,
                    "reason": exit_reason,
                    "net_pnl_twd": net,
                    "equity_after": equity,
                })
                pos_entry = pos_stop = pos_target = None
                breakeven_armed = False
                continue

        # 2. 若空手，以前一日收盤確認之訊號於今日開盤進場（零未來函數）
        if pos_entry is None and prev.ma5 is not None and prev.ma20 is not None and prev.atr14 is not None:
            trend_up = prev.close > prev.ma5 and prev.ma5 > prev.ma20
            if not trend_up:
                continue

            if variant in ("B", "C"):
                prev_range = prev.high - prev.low
                if prev.atr14 > 650.0 and prev_range > 1.2 * prev.atr14:
                    skipped_high_vol += 1
                    continue
                stop_pts = min(240.0, max(120.0, round(0.40 * prev.atr14)))
                target_pts = round(stop_pts * 1.8)
            else:
                stop_pts = 200.0
                target_pts = 350.0

            # 硬風控：單筆風險（含手續費+稅+滑價）<= 2.5% 權益，且維持率 >= 250%
            est_cost = _round_trip_cost(bar.open, bar.open - stop_pts)
            risk_twd = stop_pts * TMF_SPEC.point_value_twd + est_cost
            if risk_twd > equity * RISK_LIMITS.max_single_trade_risk_pct:
                stop_pts = max(80.0, int((equity * RISK_LIMITS.max_single_trade_risk_pct - est_cost) / TMF_SPEC.point_value_twd))
                target_pts = round(stop_pts * (1.8 if variant in ("B", "C") else 1.75))
            if (equity / TMF_SPEC.maintenance_margin_twd) < RISK_LIMITS.min_maintenance_ratio:
                continue

            pos_entry = bar.open
            pos_stop = round(pos_entry - stop_pts, 1)
            pos_target = round(pos_entry + target_pts, 1)
            pos_init_risk_pts = stop_pts
            pos_entry_date = bar.date
            breakeven_armed = False

    wins = [t for t in trades if t["net_pnl_twd"] > 0]
    losses = [t for t in trades if t["net_pnl_twd"] <= 0]
    gross_win = sum(t["net_pnl_twd"] for t in wins)
    gross_loss = abs(sum(t["net_pnl_twd"] for t in losses))
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round((len(wins) / len(trades)) * 100.0, 1) if trades else 0.0

    return {
        "variant": variant,
        "total_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": win_rate,
        "net_pnl_twd": round(equity - RISK_LIMITS.initial_capital_twd, 1),
        "ending_equity_twd": equity,
        "return_pct": round(((equity - RISK_LIMITS.initial_capital_twd) / RISK_LIMITS.initial_capital_twd) * 100.0, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "profit_factor": profit_factor,
        "min_maintenance_ratio_pct": round(min_maint_ratio, 1) if trades else round((equity / TMF_SPEC.maintenance_margin_twd) * 100.0, 1),
        "margin_calls": margin_calls,
        "skipped_high_vol_signals": skipped_high_vol,
        "open_position_at_end": pos_entry is not None,
        "trades": trades,
    }


def main() -> None:
    bars = load_tmf_day_bars(lookback_days=120)
    if len(bars) < 25:
        raise RuntimeError(f"Insufficient TMF day bars for A/B test: {len(bars)}")

    results = {v: run_variant(bars, v) for v in ("A", "B", "C")}
    report = {
        "experiment_id": "Exp-02",
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "symbol": "TMF (day_session front-month)",
        "date_range": f"{bars[0].date} ~ {bars[-1].date}",
        "bars_count": len(bars),
        "latest_bar": asdict(bars[-1]),
        "variants": {k: {fk: fv for fk, fv in v.items() if fk != "trades"} for k, v in results.items()},
        "detailed_trades": {k: v["trades"] for k, v in results.items()},
    }

    out_path = ROOT_DIR / "data" / "ab_atr_stop_report.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== Exp-02 TMF 真實歷史 A/B 實驗 ({bars[0].date} ~ {bars[-1].date}, {len(bars)} 交易日) ===")
    print(f"最新 TMF 收盤={bars[-1].close} | MA5={bars[-1].ma5} | MA20={bars[-1].ma20} | ATR14={bars[-1].atr14}")
    for v_key, label in [
        ("A", "Baseline 固定 200/350 停損利"),
        ("B", "ATR14 動態停損 + 高波動濾網"),
        ("C", "ATR14 + 高波動濾網 + 保本移損"),
    ]:
        r = results[v_key]
        print(
            f"[{v_key}] {label}: 交易={r['total_trades']}筆 | 勝率={r['win_rate_pct']}% | "
            f"淨損益=NT${r['net_pnl_twd']:+,.0f} ({r['return_pct']:+.2f}%) | "
            f"MDD={r['max_drawdown_pct']:.2f}% | PF={r['profit_factor']} | "
            f"最低維持率={r['min_maintenance_ratio_pct']:.1f}% | 追繳={r['margin_calls']}"
        )


if __name__ == "__main__":
    main()
