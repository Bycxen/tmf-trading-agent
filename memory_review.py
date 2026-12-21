"""交易復盤與持久化記憶模組 (Post-Trade Review & Memory Store)。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

from prompts import RuleBook
from simulator import ClosedTrade


@dataclass
class TradeReview:
    trade_id: str
    decision_id: str
    direction: str
    outcome: str
    net_pnl_twd: float
    close_reason: str
    what_worked: str
    blind_spot_found: str
    rule_update_applied: Optional[str]
    timestamp: str


class TradingMemoryStore:
    def __init__(self, path: Path):
        self.path = path
        self.data: Dict = {
            "strategy_version": 1,
            "domain_weights": {
                "macro_agent": 0.25,
                "equity_agent": 0.25,
                "flow_tech_agent": 0.30,
                "event_sentiment_agent": 0.20,
            },
            "lessons_learned": [],
            "reviewer_feedback_log": [],
            "rule_evolution_history": [],
            "trade_reviews": [],
        }
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def log_reviewer_feedback(
        self,
        *,
        decision_id: str,
        verdict: str,
        issues: List[str],
        suggestions: List[str],
        rule_change: Optional[Dict] = None,
    ) -> None:
        self.data["reviewer_feedback_log"].append({
            "decision_id": decision_id,
            "verdict": verdict,
            "issues": issues,
            "suggestions": suggestions,
            "rule_change": rule_change,
        })
        if rule_change:
            self.data["rule_evolution_history"].append(rule_change)
        self.save()

    def review_closed_trade(
        self,
        *,
        trade: ClosedTrade,
        aligned_agents: List[str],
        opposing_agents: List[str],
        rulebook: RuleBook,
        timestamp: str,
    ) -> TradeReview:
        outcome = "WIN" if trade.net_pnl_twd > 0 else "LOSS"
        rule_update_applied: Optional[str] = None

        weights = self.data["domain_weights"]
        if outcome == "WIN":
            for a in aligned_agents:
                if a in weights:
                    weights[a] = min(0.45, weights[a] + 0.02)
            what_worked = f"多領域共振（{', '.join(aligned_agents)}）與嚴格停利紀律有效鎖定獲利。"
            blind_spot = "持續監控高波動事件窗口，避免獲利回吐。"
        else:
            for a in aligned_agents:
                if a in weights:
                    weights[a] = max(0.10, weights[a] - 0.02)
            for a in opposing_agents:
                if a in weights:
                    weights[a] = min(0.45, weights[a] + 0.02)
            what_worked = f"硬停損機制於 {trade.exit_price:.0f} 點即時截斷虧損，成功保住維持率。"
            blind_spot = f"進場方向與 {', '.join(opposing_agents) or '盤中突發波動'} 出現背離，需提高共振門檻。"
            new_rule = "進場前優先確認籌碼與事件情緒至少三個領域同向共振，並於高波動事件前適度收窄目標距離。"
            new_ver = rulebook.add_positive_rule("master", new_rule)
            rule_update_applied = f"master 新增正向規則 (v{new_ver}): {new_rule}"
            self.data["rule_evolution_history"].append({
                "version": new_ver,
                "target_agent": "master",
                "trigger": f"post_trade_review:{trade.position_id}",
                "added_positive_rule": new_rule,
            })

        total_w = sum(weights.values())
        for k in weights:
            weights[k] = round(weights[k] / total_w, 4)

        self.data["strategy_version"] += 1
        review = TradeReview(
            trade_id=trade.position_id,
            decision_id=trade.decision_id,
            direction=trade.direction,
            outcome=outcome,
            net_pnl_twd=round(trade.net_pnl_twd, 2),
            close_reason=trade.close_reason,
            what_worked=what_worked,
            blind_spot_found=blind_spot,
            rule_update_applied=rule_update_applied,
            timestamp=timestamp,
        )
        self.data["trade_reviews"].append(asdict(review))
        self.data["lessons_learned"].append({
            "trade_id": trade.position_id,
            "outcome": outcome,
            "summary": what_worked if outcome == "WIN" else blind_spot,
            "timestamp": timestamp,
        })
        self.save()
        return review
