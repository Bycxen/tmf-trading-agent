"""微型臺指期貨 (TMF) 規格與硬風控參數設定（基準：2026 年 12 月期交所標準）。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TMFContractSpec:
    symbol: str = "TMF"
    name: str = "微型臺指期貨"
    point_value_twd: int = 10               # 每點新台幣 10 元
    initial_margin_twd: int = 35_050        # 原始保證金 (2026/08/12 調整並沿用)
    maintenance_margin_twd: int = 26_900    # 維持保證金
    tax_rate: float = 0.00002               # 期交稅：契約金額 * 10萬分之2 (雙邊各收)
    commission_per_side_twd: int = 12       # 預估單邊手續費 (可依券商議價調整)
    tick_size: int = 1                      # 最小跳動點數


@dataclass(frozen=True)
class HardRiskLimits:
    """所有負向禁令的數值邊界，由 guardrails.py 強制執行，Agent 無權覆寫。"""
    initial_capital_twd: float = 100_000.0
    equity_per_lot_twd: float = 100_000.0   # 每滿 10 萬元權益才允許 1 口，確保低槓桿
    absolute_max_lots: int = 1              # 10 萬起步階段硬上限為 1 口（權益達 20 萬以上依比例解鎖）
    min_maintenance_ratio: float = 2.50     # 維持率硬下限 250%（期交所追繳線為 100%，大幅提前保護）
    max_single_trade_risk_pct: float = 0.025  # 單筆最大停損風險 <= 總權益 2.5% (10萬時 = 2,500元 = 250點)
    min_risk_reward_ratio: float = 1.5      # 最低盈虧比要求 1.5
    max_daily_loss_pct: float = 0.04        # 單日最大虧損熔斷 4% (10萬時 = 4,000元)
    max_consecutive_losses: int = 3         # 連虧 3 筆自動進入冷卻期
    min_facts_required: int = 2             # 決策至少需附帶 2 條具來源與時間戳的事實
    max_fact_age_hours: int = 48            # 事實時效上限 48 小時，逾期由程式與 Reviewer 攔截


TMF_SPEC = TMFContractSpec()
RISK_LIMITS = HardRiskLimits()
