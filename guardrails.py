"""負向規則硬鎖引擎 (Hard-Coded Negative Guardrails)。

設計原則：
1. 所有給 LLM Agent 的規則均以「正向」撰寫於 prompts.py。
2. 所有「不得／禁止／上限／隔離」等負向約束，全部寫死在本模組的程式碼邏輯中，
   由系統在執行前強制攔截，不依賴 LLM 自律。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from config import RISK_LIMITS, TMF_SPEC


class IsolationViolationError(PermissionError):
    """違反 Agent 通訊拓撲隔離規則時拋出。"""


class RiskGuardrailError(ValueError):
    """違反防追繳或風控硬鎖時拋出。"""


class PromptPolarityError(ValueError):
    """Agent Prompt 規則若誤含負向禁令詞彙時拋出。"""


ALLOWED_CHANNELS = {
    ("master", "subagent"),
    ("subagent", "master"),
    ("master", "reviewer"),
    ("reviewer", "master"),
}


def enforce_communication_topology(sender_role: str, receiver_role: str) -> None:
    """硬鎖：禁止 Subagent 互聯、禁止 Reviewer 與 Subagent 溝通。"""
    pair = (sender_role.lower(), receiver_role.lower())
    if pair not in ALLOWED_CHANNELS:
        raise IsolationViolationError(
            f"[硬鎖攔截] 禁止通訊路徑 {sender_role} -> {receiver_role}。"
            "系統僅允許 Master 與 Subagent 雙向溝通，以及 Master 與 Reviewer 雙向溝通。"
        )


def enforce_reviewer_context_isolation(payload: Dict) -> Dict:
    """硬鎖：送交 Reviewer 前剝離所有對話歷史與 Subagent 原始脈絡，確保無上下文審查。"""
    allowed_keys = {
        "decision_id",
        "timestamp",
        "action",
        "direction",
        "lots",
        "reference_price",
        "entry_price",
        "stop_loss_price",
        "take_profit_price",
        "cited_facts",
        "master_thesis",
        "expected_holding_horizon",
    }
    return {k: payload[k] for k in allowed_keys if k in payload}


NEGATIVE_PROMPT_MARKERS = ("不得", "禁止", "不可", "不要", "嚴禁", "切勿", "NEVER", "DO NOT", "FORBIDDEN")


def assert_positive_only_rules(rules: List[str], agent_name: str) -> None:
    """硬鎖：確保寫入 Agent Prompt 的規則全數為正向表達，負向限制必須留在程式腳本。"""
    for rule in rules:
        for marker in NEGATIVE_PROMPT_MARKERS:
            if marker in rule:
                raise PromptPolarityError(
                    f"[正向規則檢查失敗] {agent_name} 的規則包含負向詞彙 '{marker}': {rule}"
                )


@dataclass
class GuardrailCheckResult:
    passed: bool
    violations: List[str]
    max_allowed_lots: int
    projected_maintenance_ratio: float
    single_trade_risk_twd: float


def evaluate_order_guardrails(
    *,
    action: str,
    direction: str,
    lots: int,
    entry_price: float,
    stop_loss_price: Optional[float],
    take_profit_price: Optional[float],
    account_equity_twd: float,
    current_open_lots: int,
    daily_pnl_twd: float,
    consecutive_losses: int,
    reviewer_approved: bool,
    estimated_slippage_pts: float = 0.0,
) -> GuardrailCheckResult:
    """開倉前強制風控檢查：確保絕不觸發追繳、不超額槓桿、不跳過 Reviewer。"""
    violations: List[str] = []

    if action == "CLOSE":
        return GuardrailCheckResult(
            passed=True,
            violations=[],
            max_allowed_lots=max(1, int(account_equity_twd // RISK_LIMITS.equity_per_lot_twd)),
            projected_maintenance_ratio=999.0,
            single_trade_risk_twd=0.0,
        )

    if not reviewer_approved:
        violations.append("未取得無上下文 Reviewer 核准，禁止執行開倉。")

    max_daily_loss = account_equity_twd * RISK_LIMITS.max_daily_loss_pct
    if daily_pnl_twd <= -max_daily_loss:
        violations.append(
            f"觸發單日虧損熔斷：當日損益 {daily_pnl_twd:,.0f} 元已達上限 -{max_daily_loss:,.0f} 元。"
        )

    if consecutive_losses >= RISK_LIMITS.max_consecutive_losses:
        violations.append(
            f"已連續虧損 {consecutive_losses} 筆，觸發冷卻保護，須完成復盤並重置後才可交易。"
        )

    dynamic_lot_cap = max(0, int(account_equity_twd // RISK_LIMITS.equity_per_lot_twd))
    total_lots_after = current_open_lots + lots
    if lots <= 0:
        violations.append("委託口數必須為正整數。")
    if total_lots_after > dynamic_lot_cap:
        violations.append(
            f"總持倉 {total_lots_after} 口超過權益上限 {dynamic_lot_cap} 口"
            f"（目前權益 {account_equity_twd:,.0f} 元，每 10 萬元僅允許 1 口）。"
        )

    required_initial = total_lots_after * TMF_SPEC.initial_margin_twd
    required_maint = total_lots_after * TMF_SPEC.maintenance_margin_twd
    if account_equity_twd < required_initial:
        violations.append(
            f"權益數 {account_equity_twd:,.0f} 元低於所需原始保證金 {required_initial:,.0f} 元。"
        )

    projected_ratio = (account_equity_twd / required_maint) if required_maint > 0 else 999.0
    if projected_ratio < RISK_LIMITS.min_maintenance_ratio:
        violations.append(
            f"預估維持率 {projected_ratio:.2%} 低於防追繳硬下限 {RISK_LIMITS.min_maintenance_ratio:.0%}。"
        )

    single_trade_risk_twd = 0.0
    if stop_loss_price is None or take_profit_price is None:
        violations.append("缺少停損價或停利價，禁止裸單開倉。")
    else:
        if direction == "LONG":
            stop_pts = entry_price - stop_loss_price
            target_pts = take_profit_price - entry_price
        else:
            stop_pts = stop_loss_price - entry_price
            target_pts = entry_price - take_profit_price

        if stop_pts <= 0:
            violations.append(f"{direction} 停損價方向錯誤（entry={entry_price}, sl={stop_loss_price}）。")
        if target_pts <= 0:
            violations.append(f"{direction} 停利價方向錯誤（entry={entry_price}, tp={take_profit_price}）。")

        if stop_pts > 0 and target_pts > 0:
            round_trip_cost_twd = (
                (TMF_SPEC.commission_per_side_twd * 2)
                + (entry_price * TMF_SPEC.point_value_twd * TMF_SPEC.tax_rate * 2)
                + (estimated_slippage_pts * TMF_SPEC.point_value_twd)
            ) * lots if estimated_slippage_pts > 0 else 0.0
            single_trade_risk_twd = stop_pts * TMF_SPEC.point_value_twd * lots + round_trip_cost_twd
            max_risk_twd = account_equity_twd * RISK_LIMITS.max_single_trade_risk_pct
            if single_trade_risk_twd > max_risk_twd:
                violations.append(
                    f"單筆停損風險（含成本滑價）{single_trade_risk_twd:,.0f} 元超過權益 2.5% 上限 {max_risk_twd:,.0f} 元。"
                )
            rr = target_pts / stop_pts
            if rr < RISK_LIMITS.min_risk_reward_ratio:
                violations.append(
                    f"盈虧比 {rr:.2f} 低於最低門檻 {RISK_LIMITS.min_risk_reward_ratio:.2f}。"
                )

    return GuardrailCheckResult(
        passed=len(violations) == 0,
        violations=violations,
        max_allowed_lots=dynamic_lot_cap,
        projected_maintenance_ratio=projected_ratio,
        single_trade_risk_twd=single_trade_risk_twd,
    )
