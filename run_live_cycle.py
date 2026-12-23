"""微台 (TMF) 即時資料 + 本機多 Agent 決策循環入口。

使用方式（Windows PowerShell）：
1. 僅抓 FinMind 真實盤後資料並存檔（0 LLM 呼叫）：
   python run_live_cycle.py --dry-fetch

2. 執行完整多 Agent 循環（預設 auto：優先走本機三層路由 tiered，其次 gemini_api，最後 offline）：
   python run_live_cycle.py
   python run_live_cycle.py --backend tiered
   python run_live_cycle.py --backend gemini_api
   python run_live_cycle.py --backend offline
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from agents import AgentBus, FactItem
from config import RISK_LIMITS, TMF_SPEC
from finmind_client import fetch_live_market_snapshot
from guardrails import enforce_reviewer_context_isolation, evaluate_order_guardrails
from llm_router import LocalLLMRouter
from prompts import RuleBook

DATA_DIR = Path(__file__).resolve().parent / "data"
RUNS_DIR = DATA_DIR / "runs"


def _compact_json(obj: Any) -> str:
    """精簡 JSON 序列化，縮減 prompt 長度以避開 Windows cmd.exe 8191 字元上限並降低 token 消耗。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _format_finmind_summary(snapshot: Dict[str, Any]) -> str:
    lines = [
        f"擷取時間: {snapshot['fetched_at']} | 區間: {snapshot['start_date']} ~ {snapshot['end_date']} | Token: {snapshot['token_configured']}",
    ]
    for fut_id in ("TMF", "TX"):
        fut = snapshot.get("futures", {}).get(fut_id, {})
        day = fut.get("day_session")
        night = fut.get("after_market")
        if day:
            lines.append(
                f"  [{fut_id} 日盤] {day.get('date')} 契約 {day.get('contract_date')} "
                f"收={day.get('close')} 漲跌={day.get('spread')} 量={day.get('volume')}"
            )
        if night:
            lines.append(
                f"  [{fut_id} 夜盤] {night.get('date')} 契約 {night.get('contract_date')} "
                f"收={night.get('close')} 漲跌={night.get('spread')} 量={night.get('volume')}"
            )
        tech = fut.get("technicals")
        if tech and tech.get("ma5") is not None:
            lines.append(
                f"  [{fut_id} 技術] MA5={tech.get('ma5')} | MA20={tech.get('ma20')} | "
                f"ATR14={tech.get('atr14')} ({tech.get('volatility_regime')})"
            )

    inst = snapshot.get("futures_institutional", {})
    if inst.get("institutions"):
        lines.append(f"  [TX 三大法人期貨未平倉 @ {inst.get('date')} ({inst.get('contract_scope', 'TX')})]")
        for role, vals in inst["institutions"].items():
            chg = vals.get("net_oi_change")
            chg_str = f" (日變動 {chg:+,})" if chg is not None else ""
            lines.append(f"    - {role}: 淨未平倉 {vals.get('net_open_interest'):+,} 口{chg_str}")

    spot = snapshot.get("spot_institutional", {})
    if spot.get("investors"):
        lines.append(f"  [全市場現貨三大法人買賣超 @ {spot.get('date')}]")
        for inv_name in ("Foreign_Investor", "Investment_Trust", "Dealer_self", "Dealer_Hedging", "total"):
            if inv_name in spot["investors"]:
                v = spot["investors"][inv_name]
                lines.append(f"    - {inv_name}: {v.get('net_billion_twd'):+.2f} 億元")

    pc_latest = (snapshot.get("options_pc_ratio") or {}).get("latest")
    if pc_latest:
        chg = pc_latest.get("pc_oi_ratio_change_pct")
        chg_str = f" (日變動 {chg:+.2f}%)" if chg is not None else ""
        lines.append(
            f"  [TAIFEX 選擇權 P/C Ratio @ {pc_latest.get('date')}] "
            f"OI 比率={pc_latest.get('pc_oi_ratio_pct')}%{chg_str} ({pc_latest.get('regime')}) | "
            f"成交量比率={pc_latest.get('pc_volume_ratio_pct')}%"
        )

    for sid, info in snapshot.get("leaders", {}).items():
        p = info.get("price")
        fl = info.get("institutional_flow")
        fl_str = ""
        if fl and fl.get("investors", {}).get("Foreign_Investor"):
            fnet = fl["investors"]["Foreign_Investor"].get("net_shares", 0)
            fl_str = f" | 外資({fl.get('date')}) {fnet:+,} 股"
        if p:
            lines.append(
                f"  [權值股 {sid}] {p.get('date')} 收={p.get('close')} 漲跌={p.get('spread')} 量={p.get('trading_volume')}{fl_str}"
            )

    us_macro = snapshot.get("us_macro", {})
    if us_macro.get("quotes"):
        lines.append("  [美股與總經隔夜快照 (Yahoo Finance)]")
        for sym, q in us_macro["quotes"].items():
            pct = q.get("change_pct")
            pct_str = f" ({pct:+.2f}%)" if pct is not None else ""
            lines.append(f"    - {q.get('label', sym)} [{q.get('date')}]: {q.get('close')}{pct_str}")

    if snapshot.get("errors"):
        lines.append(f"  [警告] 擷取異常 {len(snapshot['errors'])} 筆: {snapshot['errors'][0]}")
    return "\n".join(lines)


def _extract_reference_price(snapshot: Dict[str, Any]) -> float:
    for fut_id in ("TMF", "TX"):
        fut = snapshot.get("futures", {}).get(fut_id, {})
        # FinMind 同交易日之 after_market 為前一日 15:00~05:00 夜盤，早於當日 day_session (08:45~13:45)
        for key in ("day_session", "after_market"):
            row = fut.get(key)
            if row and row.get("close"):
                return float(row["close"])
    return 0.0


def _run_offline_cycle(snapshot: Dict[str, Any], equity: float, open_lots: int) -> Dict[str, Any]:
    """零 API 成本離線決策循環（預設保守觀望 HOLD，完整走過匯流排與無上下文隔離）。"""
    ref_price = _extract_reference_price(snapshot)
    now_iso = snapshot["fetched_at"]
    tx_day = snapshot.get("futures", {}).get("TX", {}).get("day_session") or {}
    tmf_day = snapshot.get("futures", {}).get("TMF", {}).get("day_session") or {}
    inst = snapshot.get("futures_institutional", {})
    tsmc = snapshot.get("leaders", {}).get("2330", {}).get("price") or {}

    facts: List[Dict[str, Any]] = []
    if tmf_day or tx_day:
        row = tmf_day or tx_day
        sym = "TMF" if tmf_day else "TX"
        facts.append(
            asdict(
                FactItem(
                    fact_id="FINMIND-FUT-01",
                    source=f"FinMind TaiwanFuturesDaily({sym})",
                    timestamp=f"{row.get('date', now_iso[:10])}T13:45:00",
                    statement=f"{sym} 近月({row.get('contract_date')}) 日盤收 {row.get('close')}，漲跌 {row.get('spread')}，量 {row.get('volume')}",
                )
            )
        )
    if tsmc:
        facts.append(
            asdict(
                FactItem(
                    fact_id="FINMIND-EQ-2330",
                    source="FinMind TaiwanStockPrice(2330)",
                    timestamp=f"{tsmc.get('date', now_iso[:10])}T13:30:00",
                    statement=f"台積電(2330) 收 {tsmc.get('close')}，漲跌 {tsmc.get('spread')}",
                )
            )
        )

    draft = {
        "decision_id": f"LIVE-{datetime.now().strftime('%Y%m%d-%H%M')}",
        "timestamp": now_iso,
        "action": "HOLD",
        "direction": "FLAT",
        "lots": 0,
        "reference_price": ref_price,
        "entry_price": None,
        "stop_loss_price": None,
        "take_profit_price": None,
        "cited_facts": facts,
        "master_thesis": "離線檢核模式：已完成最新 FinMind 期現貨與三大法人籌碼快照同步，維持觀望等待高盈虧比共振。",
        "expected_holding_horizon": "觀察下一交易日日盤結構",
        "institutional_summary": inst,
    }
    reviewer_input = enforce_reviewer_context_isolation(draft)
    reviewer_verdict = {
        "approved": True,
        "risk_level": "LOW",
        "verified_facts": [f["statement"] for f in reviewer_input.get("cited_facts", [])],
        "master_opinions_separated": [reviewer_input.get("master_thesis", "")],
        "issues_found": [],
        "suggestions": ["若需 LLM 深度多空研判，請以 --backend tiered 或 --backend gemini_api 執行。"],
    }
    return {
        "run_id": f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_offline",
        "mode": "live_sim",
        "timestamp": now_iso,
        "backend_used": "offline",
        "account": {"equity_twd": equity, "open_lots": open_lots},
        "market_snapshot": snapshot,
        "decision_draft": draft,
        "reviewer_verdict": reviewer_verdict,
        "guardrail_result": {"passed": True, "note": "HOLD 不開倉，無保證金追繳風險。"},
        "agent_traces": [
            {
                "agent": "offline_rule_engine",
                "role": "master",
                "task": "離線規則檢核與 FinMind 快照同步",
                "tier": "offline",
                "model": "deterministic-rules",
                "duration_sec": 0.01,
                "input": {"reference_price": ref_price, "equity_twd": equity},
                "output": draft,
            }
        ],
    }


def _run_llm_cycle(
    router: LocalLLMRouter,
    rulebook: RuleBook,
    snapshot: Dict[str, Any],
    equity: float,
    open_lots: int,
) -> Dict[str, Any]:
    bus = AgentBus()
    backend_name = router.resolve_backend()
    ref_price = _extract_reference_price(snapshot)
    agent_traces: List[Dict[str, Any]] = []

    # 1. Domain Subagent A: 籌碼與技術面（期貨日夜盤 + 三大法人期貨未平倉 + 全市場現貨買賣超 + TAIFEX 選擇權 P/C Ratio）
    pc_raw = snapshot.get("options_pc_ratio") or {}
    flow_slice = {
        "fetched_at": snapshot["fetched_at"],
        "futures": snapshot.get("futures", {}),
        "futures_institutional": snapshot.get("futures_institutional", {}),
        "spot_institutional": snapshot.get("spot_institutional", {}),
        "options_pc_ratio": {"latest": pc_raw.get("latest"), "source": pc_raw.get("source")},
    }

    def run_flow_agent(payload: Dict[str, Any]) -> Dict[str, Any]:
        parsed, trace = router.generate_json_with_trace(
            system_prompt=rulebook.render_system_prompt("flow_tech_agent"),
            user_prompt=(
                "請根據以下 FinMind 期貨日夜盤、三大法人期貨未平倉與全市場現貨買賣超資料，產出 JSON。"
                "注意：同交易日之 after_market 早於 day_session，每條事實請明確拆分 data_as_of 與 fetched_at：\n"
                '{"stance":"BULLISH|NEUTRAL|BEARISH","confidence":0-100,'
                '"facts":[{"fact_id":"...","source":"...","data_as_of":"YYYY-MM-DDTHH:MM:SS","fetched_at":"YYYY-MM-DDTHH:MM:SS","statement":"..."}],'
                '"evaluation":"...","mentioned_entities":["..."]}\n\n'
                f"資料：{_compact_json(payload)}"
            ),
            task_size="routine",
            label="tmf-flow-agent",
        )
        agent_traces.append({
            "agent": "flow_tech_agent",
            "role": "subagent",
            "task": "期貨日夜盤結構、三大法人期貨未平倉與全市場現貨籌碼分析",
            "tier": trace["tier"],
            "model": trace["model"],
            "duration_sec": trace["duration_sec"],
            "system_prompt": trace["system_prompt"],
            "input": payload,
            "output": parsed,
        })
        return parsed

    flow_report = bus.send(
        sender_name="master_strategist",
        sender_role="master",
        receiver_name="flow_tech_agent",
        receiver_role="subagent",
        message_type="collect_domain_report",
        payload=flow_slice,
        handler=run_flow_agent,
    )

    # 2. Domain Subagent B: 權值股基本面（僅看權值股資料）
    equity_slice = {
        "fetched_at": snapshot["fetched_at"],
        "leaders": snapshot.get("leaders", {}),
    }

    def run_equity_agent(payload: Dict[str, Any]) -> Dict[str, Any]:
        parsed, trace = router.generate_json_with_trace(
            system_prompt=rulebook.render_system_prompt("equity_agent"),
            user_prompt=(
                "請根據以下 FinMind 權值股行情與三大法人買賣超資料，產出 JSON。"
                "每條事實請明確拆分 data_as_of（實際市場日期）與 fetched_at（系統擷取時間）：\n"
                '{"stance":"BULLISH|NEUTRAL|BEARISH","confidence":0-100,'
                '"facts":[{"fact_id":"...","source":"...","data_as_of":"YYYY-MM-DDTHH:MM:SS","fetched_at":"YYYY-MM-DDTHH:MM:SS","statement":"..."}],'
                '"evaluation":"...","mentioned_entities":["..."]}\n\n'
                f"資料：{json.dumps(payload, ensure_ascii=False)}"
            ),
            task_size="routine",
            label="tmf-equity-agent",
        )
        agent_traces.append({
            "agent": "equity_agent",
            "role": "subagent",
            "task": "台積電／聯發科／台達電權值股動能與法人進出分析",
            "tier": trace["tier"],
            "model": trace["model"],
            "duration_sec": trace["duration_sec"],
            "system_prompt": trace["system_prompt"],
            "input": payload,
            "output": parsed,
        })
        return parsed

    equity_report = bus.send(
        sender_name="master_strategist",
        sender_role="master",
        receiver_name="equity_agent",
        receiver_role="subagent",
        message_type="collect_domain_report",
        payload=equity_slice,
        handler=run_equity_agent,
    )

    # 2.5 Domain Subagent C: 總經與美股隔夜（僅看美股半導體／ADR／殖利率／美元指數，與其餘 Subagent 嚴格隔離）
    macro_slice = {
        "fetched_at": snapshot["fetched_at"],
        "us_macro": snapshot.get("us_macro", {}),
    }

    def run_macro_agent(payload: Dict[str, Any]) -> Dict[str, Any]:
        parsed, trace = router.generate_json_with_trace(
            system_prompt=rulebook.render_system_prompt("macro_agent"),
            user_prompt=(
                "請根據以下美股半導體（SOX）、台積電 ADR（TSM）、那斯達克、標普 500、美債殖利率與美元指數收盤資料，產出 JSON。"
                "每條事實請明確拆分 data_as_of（美股交易日）與 fetched_at（系統擷取時間）：\n"
                '{"stance":"BULLISH|NEUTRAL|BEARISH","confidence":0-100,'
                '"facts":[{"fact_id":"...","source":"...","data_as_of":"YYYY-MM-DDTHH:MM:SS-05:00","fetched_at":"YYYY-MM-DDTHH:MM:SS","statement":"..."}],'
                '"evaluation":"...","mentioned_entities":["..."]}\n\n'
                f"資料：{json.dumps(payload, ensure_ascii=False)}"
            ),
            task_size="routine",
            label="tmf-macro-agent",
        )
        agent_traces.append({
            "agent": "macro_agent",
            "role": "subagent",
            "task": "美股費半／台積電 ADR／美債殖利率／美元指數隔夜跨市場方向判讀",
            "tier": trace["tier"],
            "model": trace["model"],
            "duration_sec": trace["duration_sec"],
            "system_prompt": trace["system_prompt"],
            "input": payload,
            "output": parsed,
        })
        return parsed

    macro_report = bus.send(
        sender_name="master_strategist",
        sender_role="master",
        receiver_name="macro_agent",
        receiver_role="subagent",
        message_type="collect_domain_report",
        payload=macro_slice,
        handler=run_macro_agent,
    )

    # 3. Master Strategist 綜合決策（納入保證金、交易成本、ATR14 波動率、高波動滑價與 HOLD 時 entry_price=null 規範）
    tmf_fut = snapshot.get("futures", {}).get("TMF", {})
    tmf_day = tmf_fut.get("day_session") or {}
    tmf_tech = tmf_fut.get("technicals") or {}
    day_range = float((tmf_day.get("max") or 0) - (tmf_day.get("min") or 0))
    est_slippage_pts = 10.0 if (day_range >= 500 or (tmf_tech.get("atr14") or 0) >= 650) else 4.0
    est_round_trip_cost = (
        TMF_SPEC.commission_per_side_twd * 2
        + ref_price * TMF_SPEC.point_value_twd * TMF_SPEC.tax_rate * 2
        + est_slippage_pts * TMF_SPEC.point_value_twd
    )

    master_input_summary = {
        "equity_twd": equity,
        "open_lots": open_lots,
        "reference_price": ref_price,
        "day_range_pts": day_range,
        "tmf_technicals": tmf_tech,
        "est_slippage_pts": est_slippage_pts,
        "est_round_trip_cost_twd": round(est_round_trip_cost, 1),
        "flow_tech_report": flow_report,
        "equity_report": equity_report,
        "macro_report": macro_report,
    }
    master_draft, master_trace = router.generate_json_with_trace(
        system_prompt=rulebook.render_system_prompt("master"),
        user_prompt=(
            f"帳戶權益：NT${equity:,.0f}，目前持倉：{open_lots} 口，微台最新日盤參考價：{ref_price}（日盤振幅 {day_range:.0f} 點）。\n"
            f"微台技術與波動狀態：MA5={tmf_tech.get('ma5')}、MA20={tmf_tech.get('ma20')}、ATR14={tmf_tech.get('atr14')}（{tmf_tech.get('volatility_regime')}）。\n"
            f"TMF 規格與成本：每點 NT${TMF_SPEC.point_value_twd}、原始保證金 NT${TMF_SPEC.initial_margin_twd:,}、維持保證金 NT${TMF_SPEC.maintenance_margin_twd:,}、"
            f"預估來回手續費+期交稅+高波動滑價({est_slippage_pts:.0f}點)約 NT${est_round_trip_cost:,.0f}。\n"
            "硬風控參考（由系統強制執行）：單筆含成本滑價風險上限 2.5%（NT$2,500）、盈虧比 >= 1.5、每 10 萬最多 1 口。\n"
            "規範：當 action 為 HOLD 時，entry_price/stop_loss_price/take_profit_price 均填 null，並於 reference_price 填寫最新日盤參考價；"
            "每條 cited_facts 明確拆分 data_as_of 與 fetched_at。\n"
            "請整合以下三份獨立領域報告，輸出決策草案 JSON：\n"
            '{"decision_id":"LIVE-YYYYMMDD-01","timestamp":"YYYY-MM-DDTHH:MM:SS",'
            '"action":"HOLD|OPEN","direction":"FLAT|LONG|SHORT","lots":0或1,'
            '"reference_price":數字,"entry_price":數字或null,"stop_loss_price":數字或null,"take_profit_price":數字或null,'
            '"cited_facts":[{"fact_id":"...","source":"...","data_as_of":"...","fetched_at":"...","statement":"..."}],'
            '"master_thesis":"...","expected_holding_horizon":"..."}\n\n'
            f"籌碼技術報告：{_compact_json(flow_report)}\n"
            f"權值股報告：{_compact_json(equity_report)}\n"
            f"美股總經報告：{_compact_json(macro_report)}"
        ),
        task_size="routine",
        label="tmf-master",
    )
    agent_traces.append({
        "agent": "master_strategist",
        "role": "master",
        "task": "跨領域事實整合、最差進場價風控精算與波段決策擬定",
        "tier": master_trace["tier"],
        "model": master_trace["model"],
        "duration_sec": master_trace["duration_sec"],
        "system_prompt": master_trace["system_prompt"],
        "input": master_input_summary,
        "output": master_draft,
    })

    # 4. 無上下文獨立 Reviewer（強制經由 enforce_reviewer_context_isolation 剝離脈絡）
    isolated_payload = enforce_reviewer_context_isolation(master_draft)

    def run_reviewer(payload: Dict[str, Any]) -> Dict[str, Any]:
        parsed, trace = router.generate_json_with_trace(
            system_prompt=rulebook.render_system_prompt("reviewer"),
            user_prompt=(
                "你是一位完全無前置上下文的獨立風控與事實審查官。請僅就下方決策草案逐條審查，"
                "明確分離「已驗證事實」與「主腦主觀推論」，輸出 JSON：\n"
                '{"approved":true或false,"risk_level":"LOW|MEDIUM|HIGH",'
                '"verified_facts":["..."],"master_opinions_separated":["..."],'
                '"issues_found":["..."],"suggestions":["..."]}\n\n'
                f"決策草案：{json.dumps(payload, ensure_ascii=False)}"
            ),
            task_size="routine",
            label="tmf-reviewer",
        )
        agent_traces.append({
            "agent": "independent_reviewer",
            "role": "reviewer",
            "task": "無上下文獨立事實核實、區分事實與觀點、盲點與風控審查",
            "tier": trace["tier"],
            "model": trace["model"],
            "duration_sec": trace["duration_sec"],
            "system_prompt": trace["system_prompt"],
            "input": payload,
            "output": parsed,
        })
        return parsed

    reviewer_verdict = bus.send(
        sender_name="master_strategist",
        sender_role="master",
        receiver_name="independent_reviewer",
        receiver_role="reviewer",
        message_type="submit_decision_for_review",
        payload=isolated_payload,
        handler=run_reviewer,
    )

    # 5. 硬風控程式閘門（若開倉必須通過所有負向硬鎖）
    action = str(master_draft.get("action", "HOLD")).upper()
    if action == "OPEN":
        guardrail = asdict(
            evaluate_order_guardrails(
                action="OPEN",
                direction=str(master_draft.get("direction", "LONG")).upper(),
                lots=int(master_draft.get("lots", 1)),
                entry_price=float(master_draft.get("entry_price") or ref_price),
                stop_loss_price=master_draft.get("stop_loss_price"),
                take_profit_price=master_draft.get("take_profit_price"),
                account_equity_twd=equity,
                current_open_lots=open_lots,
                daily_pnl_twd=0.0,
                consecutive_losses=0,
                reviewer_approved=bool(reviewer_verdict.get("approved", False)),
                estimated_slippage_pts=est_slippage_pts,
            )
        )
    else:
        guardrail = {"passed": True, "note": f"動作為 {action}，無開倉保證金風險。"}

    return {
        "run_id": f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{backend_name}",
        "mode": "live_sim",
        "timestamp": snapshot["fetched_at"],
        "backend_used": backend_name,
        "account": {"equity_twd": equity, "open_lots": open_lots},
        "market_snapshot": snapshot,
        "subagent_reports": {
            "flow_tech_agent": flow_report,
            "equity_agent": equity_report,
            "macro_agent": macro_report,
        },
        "decision_draft": master_draft,
        "reviewer_verdict": reviewer_verdict,
        "guardrail_result": guardrail,
        "bus_audit_log": bus.audit_log,
        "agent_traces": agent_traces,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="微台 (TMF) FinMind + 本機多 Agent 決策循環")
    parser.add_argument("--dry-fetch", action="store_true", help="僅擷取 FinMind 真實資料並存檔（不呼叫 LLM）")
    parser.add_argument(
        "--backend",
        choices=["auto", "tiered", "gemini_api", "offline"],
        default="auto",
        help="LLM 推論後端（預設 auto：優先 tiered 三層路由，其次 gemini_api，最後 offline）",
    )
    parser.add_argument("--model", default=None, help="gemini_api 模式使用的模型名稱（預設 gemini-2.5-flash）")
    parser.add_argument("--equity", type=float, default=RISK_LIMITS.initial_capital_twd, help="帳戶權益（新台幣）")
    parser.add_argument("--open-lots", type=int, default=0, help="目前持有口數")
    parser.add_argument("--lookback-days", type=int, default=45, help="FinMind 回溯天數（涵蓋 MA20 / ATR14 與週末假日）")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    rulebook = RuleBook()
    rulebook.validate_all()

    snapshot = fetch_live_market_snapshot(lookback_days=args.lookback_days)
    snapshot_path = DATA_DIR / "latest_finmind_snapshot.json"
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== FinMind 即時市場快照 ===")
    print(_format_finmind_summary(snapshot))
    print(f"已存檔：{snapshot_path}")

    if args.dry_fetch:
        return

    router = LocalLLMRouter(backend=args.backend, gemini_model=args.model)
    resolved = router.resolve_backend()
    print(f"\n=== 啟動多 Agent 決策循環 (backend={resolved}) ===")

    if resolved == "offline":
        result = _run_offline_cycle(snapshot, equity=args.equity, open_lots=args.open_lots)
    else:
        try:
            result = _run_llm_cycle(router, rulebook, snapshot, equity=args.equity, open_lots=args.open_lots)
        except Exception as exc:  # noqa: BLE001
            if args.backend != "auto":
                raise
            print(f"[警告] {resolved} 推論失敗，自動降級至離線規則引擎以維持每日存檔：{exc}")
            result = _run_offline_cycle(snapshot, equity=args.equity, open_lots=args.open_lots)
            result["fallback_from"] = resolved
            result["fallback_reason"] = str(exc)[:500]

    cycle_path = DATA_DIR / "latest_live_cycle.json"
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    cycle_path.write_text(serialized, encoding="utf-8")
    run_id = result.get("run_id") or f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{resolved}"
    archive_path = RUNS_DIR / f"{run_id}.json"
    archive_path.write_text(serialized, encoding="utf-8")

    draft = result["decision_draft"]
    verdict = result["reviewer_verdict"]
    guard = result["guardrail_result"]
    price_display = draft.get("entry_price") if draft.get("entry_price") is not None else f"ref={draft.get('reference_price')}"
    print(f"決策建議：{draft.get('action')} {draft.get('direction')} {draft.get('lots')} 口 @ {price_display}")
    print(f"Reviewer 核准：{verdict.get('approved')}（風險等級：{verdict.get('risk_level')}）")
    print(f"硬風控閘門：{'PASS' if guard.get('passed') else 'BLOCKED'}")
    print(f"完整紀錄已存檔：{cycle_path}")


if __name__ == "__main__":
    main()
