"""微台 (TMF) 10 萬元模擬撮合與逐筆盯市引擎。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from config import RISK_LIMITS, TMF_SPEC
from guardrails import RiskGuardrailError, evaluate_order_guardrails


@dataclass
class Position:
    position_id: str
    direction: str          # "LONG" or "SHORT"
    lots: int
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    opened_at: str
    decision_id: str
    entry_fee_twd: float
    entry_tax_twd: float


@dataclass
class ClosedTrade:
    position_id: str
    decision_id: str
    direction: str
    lots: int
    entry_price: float
    exit_price: float
    opened_at: str
    closed_at: str
    close_reason: str       # "TAKE_PROFIT", "STOP_LOSS", "MANUAL", "MARGIN_GUARD"
    gross_pnl_twd: float
    total_cost_twd: float
    net_pnl_twd: float
    equity_after_twd: float


class TMFSimulator:
    def __init__(self, initial_capital_twd: float = RISK_LIMITS.initial_capital_twd):
        self.initial_capital_twd = initial_capital_twd
        self.cash_balance_twd = initial_capital_twd
        self.position: Optional[Position] = None
        self.closed_trades: List[ClosedTrade] = []
        self.daily_realized_pnl_twd: float = 0.0
        self.consecutive_losses: int = 0
        self.margin_call_events: int = 0
        self.equity_curve: List[Dict] = [
            {"timestamp": "INIT", "price": None, "equity_twd": initial_capital_twd, "maintenance_ratio": None}
        ]
        self._seq = 0

    @staticmethod
    def calc_side_cost(price: float, lots: int) -> tuple[float, float]:
        contract_value = price * TMF_SPEC.point_value_twd * lots
        tax = round(contract_value * TMF_SPEC.tax_rate)
        fee = TMF_SPEC.commission_per_side_twd * lots
        return float(fee), float(tax)

    def unrealized_pnl(self, mark_price: float) -> float:
        if not self.position:
            return 0.0
        diff = (
            mark_price - self.position.entry_price
            if self.position.direction == "LONG"
            else self.position.entry_price - mark_price
        )
        return diff * TMF_SPEC.point_value_twd * self.position.lots

    def equity(self, mark_price: Optional[float] = None) -> float:
        if mark_price is None or not self.position:
            return self.cash_balance_twd
        return self.cash_balance_twd + self.unrealized_pnl(mark_price)

    def maintenance_ratio(self, mark_price: float) -> Optional[float]:
        if not self.position:
            return None
        req_maint = self.position.lots * TMF_SPEC.maintenance_margin_twd
        return self.equity(mark_price) / req_maint

    def open_position(
        self,
        *,
        direction: str,
        lots: int,
        price: float,
        stop_loss_price: float,
        take_profit_price: float,
        timestamp: str,
        decision_id: str,
        reviewer_approved: bool,
    ) -> Position:
        if self.position is not None:
            raise RiskGuardrailError("目前已有未平倉部位，單部位穩健模式須先平倉再開新倉。")

        check = evaluate_order_guardrails(
            action="OPEN",
            direction=direction,
            lots=lots,
            entry_price=price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            account_equity_twd=self.equity(price),
            current_open_lots=0,
            daily_pnl_twd=self.daily_realized_pnl_twd,
            consecutive_losses=self.consecutive_losses,
            reviewer_approved=reviewer_approved,
        )
        if not check.passed:
            raise RiskGuardrailError("；".join(check.violations))

        fee, tax = self.calc_side_cost(price, lots)
        self.cash_balance_twd -= (fee + tax)
        self._seq += 1
        self.position = Position(
            position_id=f"POS-{self._seq:04d}",
            direction=direction,
            lots=lots,
            entry_price=price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            opened_at=timestamp,
            decision_id=decision_id,
            entry_fee_twd=fee,
            entry_tax_twd=tax,
        )
        self._record_equity(timestamp, price)
        return self.position

    def on_price_tick(self, price: float, timestamp: str) -> Optional[ClosedTrade]:
        if not self.position:
            return None

        ratio = self.maintenance_ratio(price)
        if ratio is not None and ratio < 1.0:
            self.margin_call_events += 1

        if ratio is not None and ratio < RISK_LIMITS.min_maintenance_ratio:
            return self.close_position(price=price, timestamp=timestamp, reason="MARGIN_GUARD")

        if self.position.direction == "LONG" and price <= self.position.stop_loss_price:
            return self.close_position(price=price, timestamp=timestamp, reason="STOP_LOSS")
        if self.position.direction == "SHORT" and price >= self.position.stop_loss_price:
            return self.close_position(price=price, timestamp=timestamp, reason="STOP_LOSS")

        if self.position.direction == "LONG" and price >= self.position.take_profit_price:
            return self.close_position(price=price, timestamp=timestamp, reason="TAKE_PROFIT")
        if self.position.direction == "SHORT" and price <= self.position.take_profit_price:
            return self.close_position(price=price, timestamp=timestamp, reason="TAKE_PROFIT")

        self._record_equity(timestamp, price)
        return None

    def close_position(self, *, price: float, timestamp: str, reason: str = "MANUAL") -> ClosedTrade:
        if not self.position:
            raise ValueError("目前無持倉可平倉。")

        pos = self.position
        gross_pnl = self.unrealized_pnl(price)
        exit_fee, exit_tax = self.calc_side_cost(price, pos.lots)
        self.cash_balance_twd += gross_pnl - (exit_fee + exit_tax)

        total_cost = pos.entry_fee_twd + pos.entry_tax_twd + exit_fee + exit_tax
        net_pnl = gross_pnl - total_cost
        self.daily_realized_pnl_twd += net_pnl

        if net_pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        trade = ClosedTrade(
            position_id=pos.position_id,
            decision_id=pos.decision_id,
            direction=pos.direction,
            lots=pos.lots,
            entry_price=pos.entry_price,
            exit_price=price,
            opened_at=pos.opened_at,
            closed_at=timestamp,
            close_reason=reason,
            gross_pnl_twd=gross_pnl,
            total_cost_twd=total_cost,
            net_pnl_twd=net_pnl,
            equity_after_twd=self.cash_balance_twd,
        )
        self.closed_trades.append(trade)
        self.position = None
        self._record_equity(timestamp, price)
        return trade

    def _record_equity(self, timestamp: str, price: float) -> None:
        self.equity_curve.append(
            {
                "timestamp": timestamp,
                "price": price,
                "equity_twd": round(self.equity(price), 2),
                "maintenance_ratio": round(self.maintenance_ratio(price), 3) if self.position else None,
            }
        )

    def summary(self) -> Dict:
        wins = [t for t in self.closed_trades if t.net_pnl_twd > 0]
        total = len(self.closed_trades)
        net_total = sum(t.net_pnl_twd for t in self.closed_trades)
        return {
            "initial_capital_twd": self.initial_capital_twd,
            "current_equity_twd": round(self.cash_balance_twd, 2),
            "net_pnl_twd": round(net_total, 2),
            "return_pct": round((self.cash_balance_twd - self.initial_capital_twd) / self.initial_capital_twd * 100, 2),
            "total_trades": total,
            "win_rate_pct": round((len(wins) / total * 100), 2) if total else 0.0,
            "margin_call_events": self.margin_call_events,
            "open_position": self.position.position_id if self.position else None,
        }
