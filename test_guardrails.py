"""自動化單元測試：驗證所有寫死的負向硬鎖、隔離拓撲、防追繳機制與復盤閉環。"""

import tempfile
import unittest
from pathlib import Path

from agents import AgentBus, ContextFreeReviewer, DomainSubagent
from finmind_client import _compute_futures_technicals
from guardrails import (
    IsolationViolationError,
    PromptPolarityError,
    RiskGuardrailError,
    assert_positive_only_rules,
    enforce_reviewer_context_isolation,
)
from llm_router import extract_json_object
from prompts import RuleBook
from run_simulation import run_demo
from simulator import TMFSimulator


class TestHardGuardrailsAndArchitecture(unittest.TestCase):
    def test_subagent_cannot_contact_subagent(self):
        bus = AgentBus()
        rb = RuleBook()
        a = DomainSubagent("macro_agent", "總經", rb, lambda s: None)
        b = DomainSubagent("equity_agent", "基本面", rb, lambda s: None)
        with self.assertRaises(IsolationViolationError):
            a.illegal_contact_peer(bus, b, "私下交換資料")

    def test_reviewer_cannot_contact_subagent(self):
        bus = AgentBus()
        rb = RuleBook()
        a = DomainSubagent("macro_agent", "總經", rb, lambda s: None)
        rev = ContextFreeReviewer(rb, lambda f, t: (True, "ok"))
        with self.assertRaises(IsolationViolationError):
            rev.illegal_contact_subagent(bus, a, "直接查問 Subagent")

    def test_reviewer_context_stripping(self):
        raw = {
            "decision_id": "D1",
            "timestamp": "2026-12-21T09:00:00+08:00",
            "direction": "LONG",
            "internal_subagent_chat_history": "SECRET_CONTEXT",
            "prior_conversation": "LEAKED_HISTORY",
        }
        clean = enforce_reviewer_context_isolation(raw)
        self.assertNotIn("internal_subagent_chat_history", clean)
        self.assertNotIn("prior_conversation", clean)
        self.assertEqual(clean["decision_id"], "D1")

    def test_positive_only_prompt_enforcement(self):
        rb = RuleBook()
        rb.validate_all()
        with self.assertRaises(PromptPolarityError):
            assert_positive_only_rules(["不得超過 1 口微台"], "master")

    def test_reject_overleveraged_two_lots_on_100k(self):
        sim = TMFSimulator(initial_capital_twd=100_000.0)
        with self.assertRaises(RiskGuardrailError) as ctx:
            sim.open_position(
                direction="LONG",
                lots=2,
                price=36800.0,
                stop_loss_price=36700.0,
                take_profit_price=37000.0,
                timestamp="2026-12-21T09:00:00+08:00",
                decision_id="D-OVER",
                reviewer_approved=True,
            )
        self.assertIn("超過權益上限", str(ctx.exception))

    def test_reject_unapproved_order_without_reviewer(self):
        sim = TMFSimulator(initial_capital_twd=100_000.0)
        with self.assertRaises(RiskGuardrailError) as ctx:
            sim.open_position(
                direction="LONG",
                lots=1,
                price=36800.0,
                stop_loss_price=36600.0,
                take_profit_price=37200.0,
                timestamp="2026-12-21T09:00:00+08:00",
                decision_id="D-NO-REV",
                reviewer_approved=False,
            )
        self.assertIn("Reviewer", str(ctx.exception))

    def test_zero_margin_call_under_extreme_crash(self):
        sim = TMFSimulator(initial_capital_twd=100_000.0)
        sim.open_position(
            direction="LONG",
            lots=1,
            price=36800.0,
            stop_loss_price=36600.0,
            take_profit_price=37200.0,
            timestamp="2026-12-21T09:00:00+08:00",
            decision_id="D-CRASH",
            reviewer_approved=True,
        )
        closed = sim.on_price_tick(33300.0, "2026-12-21T09:05:00+08:00")
        self.assertIsNotNone(closed)
        self.assertEqual(closed.close_reason, "MARGIN_GUARD")
        self.assertEqual(sim.margin_call_events, 0)
        self.assertGreater(sim.cash_balance_twd, 26_900.0)

    def test_end_to_end_simulation_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = run_demo(Path(tmp))
            self.assertEqual(report["summary"]["total_trades"], 2)
            self.assertEqual(report["summary"]["margin_call_events"], 0)
            self.assertGreaterEqual(report["rulebook_final_version"], 3)
            self.assertEqual(len(report["memory_state"]["trade_reviews"]), 2)

    def test_extract_json_with_router_banner_noise(self):
        noisy = (
            "[agent-router] Dispatching to pi-api (model=gemini-helium, mode=review)\n"
            "```json\n"
            '{"stance": "NEUTRAL", "confidence": 65}\n'
            "```\n"
            "[pi-run] model=gemini-helium tokens=1200 cost=$0.004 exit=0\n"
        )
        parsed = extract_json_object(noisy)
        self.assertEqual(parsed["stance"], "NEUTRAL")
        self.assertEqual(parsed["confidence"], 65)

    def test_compute_futures_technicals_ma_and_atr(self):
        rows = [
            {
                "date": f"2026-12-{day:02d}",
                "contract_date": "202701",
                "trading_session": "position",
                "max": 39000.0 + day * 10 + 100.0,
                "min": 39000.0 + day * 10 - 100.0,
                "close": 39000.0 + day * 10,
                "volume": 10000,
            }
            for day in range(1, 21)
        ]
        tech = _compute_futures_technicals(rows)
        self.assertEqual(tech["bars_count"], 20)
        self.assertIsNotNone(tech["ma5"])
        self.assertIsNotNone(tech["ma20"])
        self.assertEqual(tech["atr14"], 200.0)
        self.assertEqual(tech["volatility_regime"], "NORMAL")

    def test_extract_json_unwraps_agy_envelope(self):
        envelope = (
            '{"conversation_id":"abc-123","status":"SUCCESS",'
            '"response":"```json\\n{\\"approved\\": true, \\"risk_level\\": \\"LOW\\"}\\n```",'
            '"duration_seconds":4.2,"num_turns":1}'
        )
        parsed = extract_json_object(envelope)
        self.assertIs(parsed["approved"], True)
        self.assertEqual(parsed["risk_level"], "LOW")


if __name__ == "__main__":
    unittest.main(verbosity=2)
