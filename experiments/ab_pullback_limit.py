"""Exp-04: 真實微台 (TMF) 日盤歷史 A/B 實驗 — 回測支撐限價掛單 + TAIFEX 選擇權 P/C Ratio 濾網。

銜接 Exp-02 發現：
  在 4 萬點、ATR14 ~ 1,459 點的高波動行情下，NT$100,000 本金受限於單筆 2.5% 硬停損（上限 ~220-240 點），
  直接追逐日盤開盤價易遭盤中雜訊洗出（Baseline 勝率 33.3%、PF 0.75）。
  本實驗使用相同近 120 日真實 FinMind TMF 日盤資料 + 同期 TAIFEX 官方選擇權 Put/Call Ratio，對照三組策略：
    - Strategy A (Baseline): close > MA5 > MA20 隔日開盤市價追多，固定 200 點停損 / 350 點停利
    - Strategy B (回測支撐限價掛單): 同趨勢條件，但改於前日收盤回檔 0.25 * ATR14 掛限價單進場（不追高），
      停損 220 點 / 停利 400 點（R:R = 1.82）
    - Strategy C (限價掛單 + TAIFEX P/C OI Ratio >= 80% 籌碼濾網): 同 B，並要求前日 TAIFEX 選擇權
      Put/Call 未平倉比率 >= 80%（避開上檔 Call OI 沉重壓力的逆風盤）
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import RISK_LIMITS, TMF_SPEC  # noqa: E402
from experiments.ab_atr_stop import DailyBar, _round_trip_cost, load_tmf_day_bars  # noqa: E402
from taifex_client import fetch_taifex_pc_ratio_history  # noqa: E402


def run_pullback_variant(
    bars: List[DailyBar],
    pc_by_date: Dict[str, float],
    variant: str,
) -> Dict[str, Any]:
    equity = RISK_LIMITS.initial_capital_twd
    peak_equity = equity
    max_dd_pct = 0.0
    min_maint_ratio = 999.0
    margin_calls = 0

    pos_entry: Optional[float] = None
    pos_stop: Optional[float] = None
    pos_target: Optional[float] = None
    pos_entry_date: str = ""
    trades: List[Dict[str, Any]] = []
    skipped_pc_filter = 0
    unfilled_limits = 0

    for i in range(20, len(bars)):
        prev = bars[i - 1]
        bar = bars[i]

        # 1. 持倉盯市（保守先判停損）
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
                exit_reason = "STOP_LOSS"
            elif bar.high >= pos_target:
                exit_price = max(bar.open, pos_target)
                exit_reason = "TAKE_PROFIT"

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
                continue

        # 2. 空手尋覓進場（無未來函數）
        if pos_entry is None and prev.ma5 is not None and prev.ma20 is not None and prev.atr14 is not None:
            if not (prev.close > prev.ma5 and prev.ma5 > prev.ma20):
                continue

            if variant == "C":
                prev_pc = pc_by_date.get(prev.date)
                if prev_pc is not None and prev_pc < 80.0:
                    skipped_pc_filter += 1
                    continue

            if variant == "A":
                entry_price = bar.open
                stop_pts = 200.0
                target_pts = 350.0
            else:
                limit_price = round(prev.close - 0.25 * prev.atr14, 1)
                # 僅在當日價格回測至限價位且未直接跳空崩跌超過停損時成交
                if bar.low > limit_price:
                    unfilled_limits += 1
                    continue
                entry_price = min(bar.open, limit_price)
                stop_pts = 220.0
                target_pts = 400.0

            est_cost = _round_trip_cost(entry_price, entry_price - stop_pts)
            risk_twd = stop_pts * TMF_SPEC.point_value_twd + est_cost
            if risk_twd > equity * RISK_LIMITS.max_single_trade_risk_pct:
                stop_pts = max(80.0, int((equity * RISK_LIMITS.max_single_trade_risk_pct - est_cost) / TMF_SPEC.point_value_twd))
                target_pts = round(stop_pts * 1.8)
            if (equity / TMF_SPEC.maintenance_margin_twd) < RISK_LIMITS.min_maintenance_ratio:
                continue

            pos_entry = entry_price
            pos_stop = round(entry_price - stop_pts, 1)
            pos_target = round(entry_price + target_pts, 1)
            pos_entry_date = bar.date

            # 若同日成交後當日最低價已穿過停損，保守視為同日觸損（限價單成交後同日風險檢核）
            if variant in ("B", "C") and bar.low <= pos_stop:
                gross = (pos_stop - pos_entry) * TMF_SPEC.point_value_twd
                cost = _round_trip_cost(pos_entry, pos_stop)
                net = round(gross - cost, 1)
                equity = round(equity + net, 1)
                peak_equity = max(peak_equity, equity)
                dd_pct = ((peak_equity - equity) / peak_equity) * 100.0 if peak_equity > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd_pct)
                trades.append({
                    "entry_date": pos_entry_date,
                    "exit_date": bar.date,
                    "entry": pos_entry,
                    "exit": pos_stop,
                    "reason": "SAME_DAY_STOP_LOSS",
                    "net_pnl_twd": net,
                    "equity_after": equity,
                })
                pos_entry = pos_stop = pos_target = None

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
        "min_maintenance_ratio_pct": round(min_maint_ratio, 1) if trades and min_maint_ratio < 999 else round((equity / TMF_SPEC.maintenance_margin_twd) * 100.0, 1),
        "margin_calls": margin_calls,
        "skipped_pc_filter": skipped_pc_filter,
        "unfilled_limits": unfilled_limits,
        "trades": trades,
    }


def main() -> None:
    bars = load_tmf_day_bars(lookback_days=120)
    pc_hist = fetch_taifex_pc_ratio_history(lookback_days=120)
    pc_by_date = {r["date"]: r["pc_oi_ratio_pct"] for r in pc_hist if r.get("pc_oi_ratio_pct") is not None}

    results = {v: run_pullback_variant(bars, pc_by_date, v) for v in ("A", "B", "C")}
    report = {
        "experiment_id": "Exp-04",
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "date_range": f"{bars[0].date} ~ {bars[-1].date}",
        "bars_count": len(bars),
        "taifex_pc_rows": len(pc_by_date),
        "variants": {k: {fk: fv for fk, fv in v.items() if fk != "trades"} for k, v in results.items()},
    }
    out_path = ROOT_DIR / "data" / "ab_pullback_limit_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== Exp-04 回測支撐限價掛單 + TAIFEX P/C Ratio 濾網 ({bars[0].date} ~ {bars[-1].date}, P/C={len(pc_by_date)}日) ===")
    for k, label in [
        ("A", "Baseline 開盤追多 (200/350)"),
        ("B", "回檔 0.25*ATR 限價單 (220/400)"),
        ("C", "限價單 + P/C OI >= 80% 濾網"),
    ]:
        r = results[k]
        print(
            f"[{k}] {label}: 交易={r['total_trades']}筆 | 勝率={r['win_rate_pct']}% | "
            f"淨損益=NT${r['net_pnl_twd']:+,.0f} ({r['return_pct']:+.2f}%) | "
            f"MDD={r['max_drawdown_pct']:.2f}% | PF={r['profit_factor']} | "
            f"最低維持率={r['min_maintenance_ratio_pct']:.1f}% | 追繳={r['margin_calls']} | "
            f"未成交={r['unfilled_limits']} | P/C過濾={r['skipped_pc_filter']}"
        )


if __name__ == "__main__":
    main()
