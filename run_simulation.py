"""端對端微台 (TMF) 多 Agent 模擬執行腳本。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from agents import (
    AgentBus,
    ContextFreeReviewer,
    DomainSubagent,
    FactItem,
    MasterStrategist,
    SubagentReport,
    TradeDecisionDraft,
)
from memory_review import TradingMemoryStore
from prompts import RuleBook
from simulator import TMFSimulator


def build_demo_subagents(rulebook: RuleBook) -> Dict[str, DomainSubagent]:
    def macro_provider(snap: Dict) -> SubagentReport:
        m = snap["macro"]
        return SubagentReport(
            agent_name="macro_agent",
            domain="總經與美股資金",
            stance=m["stance"],
            confidence=m["confidence"],
            facts=[FactItem("macro-1", m["source"], m["timestamp"], m["statement"], "SOX/US10Y", m["value"])],
            evaluation=m["eval"],
        )

    def equity_provider(snap: Dict) -> SubagentReport:
        e = snap["equity"]
        return SubagentReport(
            agent_name="equity_agent",
            domain="台股權值股基本面",
            stance=e["stance"],
            confidence=e["confidence"],
            facts=[FactItem("eq-1", e["source"], e["timestamp"], e["statement"], e["entity"], e["value"])],
            evaluation=e["eval"],
            mentioned_entities=[e["entity"]],
        )

    def flow_provider(snap: Dict) -> SubagentReport:
        f = snap["flow"]
        return SubagentReport(
            agent_name="flow_tech_agent",
            domain="期權籌碼與技術面",
            stance=f["stance"],
            confidence=f["confidence"],
            facts=[FactItem("flow-1", f["source"], f["timestamp"], f["statement"], "TMF", f["value"])],
            evaluation=f["eval"],
        )

    def event_provider(snap: Dict) -> SubagentReport:
        ev = snap["event"]
        return SubagentReport(
            agent_name="event_sentiment_agent",
            domain="事件行事曆與新聞情緒",
            stance=ev["stance"],
            confidence=ev["confidence"],
            facts=[FactItem("evt-1", ev["source"], ev["timestamp"], ev["statement"], "MARKET", ev["value"])],
            evaluation=ev["eval"],
        )

    return {
        "macro_agent": DomainSubagent("macro_agent", "總經與美股資金", rulebook, macro_provider),
        "equity_agent": DomainSubagent("equity_agent", "台股權值股基本面", rulebook, equity_provider),
        "flow_tech_agent": DomainSubagent("flow_tech_agent", "期權籌碼與技術面", rulebook, flow_provider),
        "event_sentiment_agent": DomainSubagent("event_sentiment_agent", "事件行事曆與新聞情緒", rulebook, event_provider),
    }


def independent_fact_verifier(fact: FactItem, _now_iso: str) -> tuple[bool, str]:
    if not fact.source or not fact.statement:
        return False, "缺少來源或事實陳述"
    return True, "已核對來源與數值格式"


def run_demo(output_dir: Path) -> Dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    mem_path = output_dir / "memory_store.json"
    if mem_path.exists():
        mem_path.unlink()

    rulebook = RuleBook()
    rulebook.validate_all()
    bus = AgentBus()
    subagents = build_demo_subagents(rulebook)
    reviewer = ContextFreeReviewer(rulebook, independent_fact_verifier)
    master = MasterStrategist(bus, rulebook, subagents, reviewer)
    sim = TMFSimulator(initial_capital_twd=100_000.0)
    memory = TradingMemoryStore(mem_path)

    timeline_events: List[Dict] = []

    snap1 = {
        "now": "2026-12-21T09:00:00+08:00",
        "price": 36800.0,
        "macro": {
            "stance": "BULLISH",
            "confidence": 78,
            "source": "費城半導體指數盤後資料",
            "timestamp": "2026-12-21T05:30:00+08:00",
            "statement": "費城半導體指數上漲 1.4%，台積電 ADR 溢價擴大至 12.1%。",
            "value": "+1.4%",
            "eval": "美股科技動能偏多，有利台指期開盤支撐。",
        },
        "equity": {
            "stance": "BULLISH",
            "confidence": 82,
            "entity": "台積電(2330)",
            "source": "公開資訊觀測站",
            "timestamp": "2026-12-20T18:00:00+08:00",
            "statement": "台積電先進製程產能利用率維持高檔，外資上調 Q1 營收預期。",
            "value": "上調 Q1 預期",
            "eval": "權值王基本面強勁，對大盤具正向拉動。",
        },
        "flow": {
            "stance": "BULLISH",
            "confidence": 70,
            "source": "期交所盤後籌碼（刻意注入 72 小時舊資料測試 Reviewer）",
            "timestamp": "2026-12-18T08:00:00+08:00",
            "statement": "外資期貨淨空單縮減 4,700 口，技術面站穩 5 日線。",
            "value": "-4,700口",
            "eval": "籌碼壓力緩解，偏多看待。",
        },
        "event": {
            "stance": "NEUTRAL",
            "confidence": 65,
            "source": "財經事件行事曆",
            "timestamp": "2026-12-21T08:30:00+08:00",
            "statement": "未來 48 小時無美國 CPI 或 FOMC 重大利率決議。",
            "value": "無重大事件",
            "eval": "事件風險低，適合順勢操作。",
        },
        "entity_cross_domain": {
            "event_sentiment_agent": {
                "台積電(2330)": {
                    "source": "財經即時新聞彙整",
                    "timestamp": "2026-12-21T08:15:00+08:00",
                    "statement": "台積電(2330)近 24 小時未出現負面供應鏈或法規突發消息，市場情緒偏正向。",
                    "value": "正向/無負面突發",
                }
            },
            "flow_tech_agent": {
                "台積電(2330)": {
                    "source": "證交所外資買賣超日報",
                    "timestamp": "2026-12-20T16:30:00+08:00",
                    "statement": "外資近一日買超台積電(2330)現貨，股價守穩月線支撐。",
                    "value": "外資買超",
                }
            },
        },
    }

    reports1, cross1 = master.gather_and_cross_check(snap1)
    draft1_v1 = TradeDecisionDraft(
        decision_id="DEC-001-v1",
        timestamp=snap1["now"],
        action="OPEN",
        direction="LONG",
        lots=1,
        entry_price=36800.0,
        stop_loss_price=36600.0,
        take_profit_price=37160.0,
        cited_facts=[
            reports1["macro_agent"].facts[0],
            reports1["equity_agent"].facts[0],
            reports1["flow_tech_agent"].facts[0],
            *cross1,
        ],
        master_thesis="總經科技偏多且台積電(2330)跨領域核實無負面事件、外資買超，擬於 36,800 做多 1 口微台，嚴設 200 點停損與 360 點停利。",
        expected_holding_horizon="1-2 交易日",
        supporting_agents=["macro_agent", "equity_agent", "flow_tech_agent"],
        opposing_agents=[],
    )

    verdict1_v1 = master.submit_for_review(draft1_v1)
    rule_change_1 = master.apply_reviewer_feedback_to_rules(verdict1_v1)
    memory.log_reviewer_feedback(
        decision_id=draft1_v1.decision_id,
        verdict="REJECT",
        issues=verdict1_v1.issues_found,
        suggestions=verdict1_v1.suggestions,
        rule_change=rule_change_1,
    )
    timeline_events.append({
        "stage": "DEC-001-v1 審查駁回與規則演進",
        "approved": verdict1_v1.approved,
        "issues": verdict1_v1.issues_found,
        "rule_change": rule_change_1,
    })

    fresh_flow_fact = FactItem(
        fact_id="flow-1-fresh",
        source="期交所盤後籌碼（最新更新）",
        timestamp="2026-12-20T17:00:00+08:00",
        statement="外資 12/20 盤後台指期淨空單再縮減 3,200 口，Put/Call Ratio 升至 1.12。",
        entity="TMF",
        verified_value="-3,200口 / PCR 1.12",
    )
    draft1_v2 = TradeDecisionDraft(
        decision_id="DEC-001-v2",
        timestamp="2026-12-21T09:05:00+08:00",
        action="OPEN",
        direction="LONG",
        lots=1,
        entry_price=36800.0,
        stop_loss_price=36600.0,
        take_profit_price=37160.0,
        cited_facts=[
            reports1["macro_agent"].facts[0],
            reports1["equity_agent"].facts[0],
            fresh_flow_fact,
            *cross1,
        ],
        master_thesis="已補齊 12/20 最新期交所籌碼（淨空單續減、PCR 1.12），結合美股科技與台積電基本面共振，於 36,800 做多 1 口微台。",
        expected_holding_horizon="1-2 交易日",
        supporting_agents=["macro_agent", "equity_agent", "flow_tech_agent"],
        opposing_agents=[],
    )
    verdict1_v2 = master.submit_for_review(draft1_v2)
    memory.log_reviewer_feedback(
        decision_id=draft1_v2.decision_id,
        verdict="APPROVE" if verdict1_v2.approved else "REJECT",
        issues=verdict1_v2.issues_found,
        suggestions=verdict1_v2.suggestions,
    )
    timeline_events.append({
        "stage": "DEC-001-v2 複審核准並開倉做多",
        "approved": verdict1_v2.approved,
        "verified_facts_count": len(verdict1_v2.verified_facts),
    })

    sim.open_position(
        direction=draft1_v2.direction,
        lots=draft1_v2.lots,
        price=draft1_v2.entry_price,
        stop_loss_price=draft1_v2.stop_loss_price,
        take_profit_price=draft1_v2.take_profit_price,
        timestamp=draft1_v2.timestamp,
        decision_id=draft1_v2.decision_id,
        reviewer_approved=verdict1_v2.approved,
    )

    closed1 = None
    for ts, px in [
        ("2026-12-21T10:00:00+08:00", 36920.0),
        ("2026-12-21T11:30:00+08:00", 37050.0),
        ("2026-12-21T13:15:00+08:00", 37170.0),
    ]:
        closed1 = sim.on_price_tick(px, ts)
        if closed1:
            break

    memory.review_closed_trade(
        trade=closed1,
        aligned_agents=draft1_v2.supporting_agents,
        opposing_agents=draft1_v2.opposing_agents,
        rulebook=rulebook,
        timestamp="2026-12-21T13:20:00+08:00",
    )

    draft2 = TradeDecisionDraft(
        decision_id="DEC-002-v1",
        timestamp="2026-12-21T15:30:00+08:00",
        action="OPEN",
        direction="SHORT",
        lots=1,
        entry_price=37150.0,
        stop_loss_price=37350.0,
        take_profit_price=36800.0,
        cited_facts=[
            FactItem("macro-2", "美債10年期殖利率報價", "2026-12-21T15:00:00+08:00", "美債殖利率盤中急彈 6 bps，壓抑科技期貨。", "US10Y", "+6bps"),
            FactItem("flow-2", "夜盤技術壓力位", "2026-12-21T15:20:00+08:00", "微台於 37,180 前高壓力區出現上影線。", "TMF", "37180"),
        ],
        master_thesis="夜盤前高壓力與美債殖利率反彈同步出現，於 37,150 輕倉 1 口試空，嚴守 200 點停損。",
        expected_holding_horizon="夜盤短線",
        supporting_agents=["macro_agent", "flow_tech_agent"],
        opposing_agents=["equity_agent"],
    )
    verdict2 = master.submit_for_review(draft2)
    memory.log_reviewer_feedback(
        decision_id=draft2.decision_id,
        verdict="APPROVE" if verdict2.approved else "REJECT",
        issues=verdict2.issues_found,
        suggestions=verdict2.suggestions,
    )
    sim.open_position(
        direction=draft2.direction,
        lots=draft2.lots,
        price=draft2.entry_price,
        stop_loss_price=draft2.stop_loss_price,
        take_profit_price=draft2.take_profit_price,
        timestamp=draft2.timestamp,
        decision_id=draft2.decision_id,
        reviewer_approved=verdict2.approved,
    )

    closed2 = None
    for ts, px in [
        ("2026-12-21T17:00:00+08:00", 37260.0),
        ("2026-12-21T20:30:00+08:00", 37360.0),
    ]:
        closed2 = sim.on_price_tick(px, ts)
        if closed2:
            break

    memory.review_closed_trade(
        trade=closed2,
        aligned_agents=draft2.supporting_agents,
        opposing_agents=draft2.opposing_agents,
        rulebook=rulebook,
        timestamp="2026-12-21T20:35:00+08:00",
    )

    report = {
        "summary": sim.summary(),
        "rulebook_final_version": rulebook.version,
        "rulebook_rules": rulebook.rules_by_agent,
        "communication_audit_log": bus.audit_log,
        "timeline_events": timeline_events,
        "closed_trades": [t.__dict__ for t in sim.closed_trades],
        "equity_curve": sim.equity_curve,
        "memory_state": memory.data,
    }
    report_path = output_dir / "simulation_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    res = run_demo(Path(__file__).parent / "data")
    print(json.dumps(res["summary"], ensure_ascii=False, indent=2))
    print(f"Rulebook version: v{res['rulebook_final_version']}")
    print(f"Audit hops: {len(res['communication_audit_log'])}")
