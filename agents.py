"""Hub-and-Spoke 多 Agent 交易決策架構與無上下文獨立 Reviewer。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from config import RISK_LIMITS
from guardrails import (
    enforce_communication_topology,
    enforce_reviewer_context_isolation,
)
from prompts import RuleBook


@dataclass
class FactItem:
    fact_id: str
    source: str
    timestamp: str
    statement: str
    entity: Optional[str] = None
    verified_value: Optional[str] = None


@dataclass
class SubagentReport:
    agent_name: str
    domain: str
    stance: str
    confidence: int
    facts: List[FactItem]
    evaluation: str
    mentioned_entities: List[str] = field(default_factory=list)


@dataclass
class TradeDecisionDraft:
    decision_id: str
    timestamp: str
    action: str
    direction: str
    lots: int
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    cited_facts: List[FactItem]
    master_thesis: str
    expected_holding_horizon: str
    supporting_agents: List[str] = field(default_factory=list)
    opposing_agents: List[str] = field(default_factory=list)


@dataclass
class ReviewerVerdict:
    decision_id: str
    approved: bool
    verified_facts: List[str]
    master_opinions_separated: List[str]
    issues_found: List[str]
    suggestions: List[str]
    risk_level: str


class AgentBus:
    def __init__(self) -> None:
        self.audit_log: List[Dict[str, Any]] = []

    def send(
        self,
        *,
        sender_name: str,
        sender_role: str,
        receiver_name: str,
        receiver_role: str,
        message_type: str,
        payload: Any,
        handler: Callable[[Any], Any],
    ) -> Any:
        enforce_communication_topology(sender_role, receiver_role)
        self.audit_log.append({
            "from": f"{sender_name}({sender_role})",
            "to": f"{receiver_name}({receiver_role})",
            "type": message_type,
        })
        return handler(payload)


class DomainSubagent:
    def __init__(self, name: str, domain: str, rulebook: RuleBook, knowledge_provider: Callable[[Dict], SubagentReport]):
        self.name = name
        self.role = "subagent"
        self.domain = domain
        self.rulebook = rulebook
        self._provider = knowledge_provider

    def collect(self, market_snapshot: Dict) -> SubagentReport:
        _ = self.rulebook.render_system_prompt(self.name)
        return self._provider(market_snapshot)

    def answer_followup(self, query: Dict) -> FactItem:
        entity = query["entity"]
        snapshot = query["market_snapshot"]
        entity_db = snapshot.get("entity_cross_domain", {}).get(self.name, {})
        if entity in entity_db:
            rec = entity_db[entity]
            return FactItem(
                fact_id=f"{self.name}-q-{entity}",
                source=rec["source"],
                timestamp=rec["timestamp"],
                statement=rec["statement"],
                entity=entity,
                verified_value=rec.get("value"),
            )
        return FactItem(
            fact_id=f"{self.name}-q-{entity}-none",
            source=f"{self.domain}資料庫",
            timestamp=snapshot["now"],
            statement=f"目前在 {self.domain} 領域未查到關於 {entity} 的額外重大變化。",
            entity=entity,
        )

    def illegal_contact_peer(self, bus: AgentBus, peer: "DomainSubagent", msg: str) -> None:
        bus.send(
            sender_name=self.name,
            sender_role=self.role,
            receiver_name=peer.name,
            receiver_role=peer.role,
            message_type="peer_chat",
            payload=msg,
            handler=lambda x: x,
        )


class ContextFreeReviewer:
    def __init__(self, rulebook: RuleBook, fact_verifier: Callable[[FactItem, str], tuple[bool, str]]):
        self.name = "independent_reviewer"
        self.role = "reviewer"
        self.rulebook = rulebook
        self._fact_verifier = fact_verifier

    def review(self, raw_decision_payload: Dict) -> ReviewerVerdict:
        clean = enforce_reviewer_context_isolation(raw_decision_payload)
        _ = self.rulebook.render_system_prompt("reviewer")

        now_iso = clean["timestamp"]
        now_dt = datetime.fromisoformat(now_iso)
        facts: List[FactItem] = clean["cited_facts"]

        verified_facts: List[str] = []
        issues: List[str] = []
        suggestions: List[str] = []

        if len(facts) < RISK_LIMITS.min_facts_required:
            issues.append(f"決策引用事實僅 {len(facts)} 條，少於最低標準 {RISK_LIMITS.min_facts_required} 條。")
            suggestions.append("請主腦補齊至少 2 個不同領域且具明確時間戳的已驗證事實。")

        for f in facts:
            f_dt = datetime.fromisoformat(f.timestamp)
            age_hours = (now_dt - f_dt).total_seconds() / 3600.0
            if age_hours > RISK_LIMITS.max_fact_age_hours:
                issues.append(f"過時資訊：[{f.fact_id}] {f.statement}（已過期 {age_hours:.1f} 小時，超過 48 小時標準）。")
                suggestions.append(f"請更新 {f.source} 相關領域 Subagent 的正向查核規則，優先提供 48 小時內最新數據並重新取得。")
                continue

            ok, note = self._fact_verifier(f, now_iso)
            if ok:
                verified_facts.append(f"[{f.source} @ {f.timestamp}] {f.statement}")
            else:
                issues.append(f"事實核實異常：[{f.fact_id}] {note}")
                suggestions.append(f"請重新核對 {f.source} 原始數據後再提交決策。")

        thesis = clean["master_thesis"]
        direction = clean["direction"]
        entry = clean["entry_price"]
        sl = clean["stop_loss_price"]
        tp = clean["take_profit_price"]
        stop_pts = abs(entry - sl)
        target_pts = abs(tp - entry)

        if "外資大賣" in thesis and direction == "LONG" and "已轉買" not in thesis:
            issues.append("邏輯衝突：主腦觀點提及外資大賣壓力，卻未說明為何仍採多單進場。")
            suggestions.append("請補充籌碼面轉折證據，或改採觀望／縮減目標距離。")

        if stop_pts > 0 and (target_pts / stop_pts) < RISK_LIMITS.min_risk_reward_ratio:
            issues.append(f"風險報酬失衡：目前盈虧比 {target_pts / stop_pts:.2f} 低於 1.5。")
            suggestions.append("請調整進場點位或停利目標使盈虧比達 1.5 以上。")

        approved = len(issues) == 0
        risk_level = "LOW" if approved else ("HIGH" if len(issues) >= 2 else "MEDIUM")

        return ReviewerVerdict(
            decision_id=clean["decision_id"],
            approved=approved,
            verified_facts=verified_facts,
            master_opinions_separated=[thesis],
            issues_found=issues,
            suggestions=suggestions,
            risk_level=risk_level,
        )

    def illegal_contact_subagent(self, bus: AgentBus, subagent: DomainSubagent, msg: str) -> None:
        bus.send(
            sender_name=self.name,
            sender_role=self.role,
            receiver_name=subagent.name,
            receiver_role=subagent.role,
            message_type="reviewer_to_subagent",
            payload=msg,
            handler=lambda x: x,
        )


class MasterStrategist:
    def __init__(self, bus: AgentBus, rulebook: RuleBook, subagents: Dict[str, DomainSubagent], reviewer: ContextFreeReviewer):
        self.name = "master_strategist"
        self.role = "master"
        self.bus = bus
        self.rulebook = rulebook
        self.subagents = subagents
        self.reviewer = reviewer

    def gather_and_cross_check(self, market_snapshot: Dict) -> tuple[Dict[str, SubagentReport], List[FactItem]]:
        reports: Dict[str, SubagentReport] = {}
        for name, agent in self.subagents.items():
            reports[name] = self.bus.send(
                sender_name=self.name,
                sender_role=self.role,
                receiver_name=name,
                receiver_role=agent.role,
                message_type="collect_domain_report",
                payload=market_snapshot,
                handler=agent.collect,
            )

        cross_facts: List[FactItem] = []
        equity_report = reports.get("equity_agent")
        if equity_report and equity_report.mentioned_entities:
            for entity in equity_report.mentioned_entities:
                for target_name in ("event_sentiment_agent", "flow_tech_agent"):
                    if target_name in self.subagents:
                        target = self.subagents[target_name]
                        fact = self.bus.send(
                            sender_name=self.name,
                            sender_role=self.role,
                            receiver_name=target_name,
                            receiver_role=target.role,
                            message_type=f"cross_query:{entity}",
                            payload={"entity": entity, "market_snapshot": market_snapshot},
                            handler=target.answer_followup,
                        )
                        cross_facts.append(fact)
        return reports, cross_facts

    def submit_for_review(self, draft: TradeDecisionDraft) -> ReviewerVerdict:
        payload = {
            "decision_id": draft.decision_id,
            "timestamp": draft.timestamp,
            "action": draft.action,
            "direction": draft.direction,
            "lots": draft.lots,
            "entry_price": draft.entry_price,
            "stop_loss_price": draft.stop_loss_price,
            "take_profit_price": draft.take_profit_price,
            "cited_facts": draft.cited_facts,
            "master_thesis": draft.master_thesis,
            "expected_holding_horizon": draft.expected_holding_horizon,
            "internal_subagent_chat_history": "SHOULD_BE_STRIPPED_BY_GUARDRAIL",
        }
        return self.bus.send(
            sender_name=self.name,
            sender_role=self.role,
            receiver_name=self.reviewer.name,
            receiver_role=self.reviewer.role,
            message_type="submit_decision_review",
            payload=payload,
            handler=self.reviewer.review,
        )

    def apply_reviewer_feedback_to_rules(self, verdict: ReviewerVerdict) -> Optional[Dict]:
        if verdict.approved:
            return None
        for issue in verdict.issues_found:
            if "過時資訊" in issue:
                new_rule = "每次回報籌碼與未平倉數據時，優先核對期交所當日或前一交易日最新公告並明確標註 ISO 時間戳。"
                ver = self.rulebook.add_positive_rule("flow_tech_agent", new_rule)
                return {
                    "version": ver,
                    "target_agent": "flow_tech_agent",
                    "trigger": f"reviewer_reject:{verdict.decision_id}",
                    "added_positive_rule": new_rule,
                }
            if "邏輯衝突" in issue:
                new_rule = "擬定多空方向前，明確對照籌碼壓力與基本面利多的主次關係並寫明轉折條件。"
                ver = self.rulebook.add_positive_rule("master", new_rule)
                return {
                    "version": ver,
                    "target_agent": "master",
                    "trigger": f"reviewer_reject:{verdict.decision_id}",
                    "added_positive_rule": new_rule,
                }
        return None
