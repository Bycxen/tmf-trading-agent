"""純正向 Agent 規則庫 (Positive-Only Prompt Rules)。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

from guardrails import assert_positive_only_rules


@dataclass
class RuleBook:
    version: int = 1
    rules_by_agent: Dict[str, List[str]] = field(default_factory=lambda: {
        "master": [
            "以長期穩健複利與資本保全為首要目標，優先選擇高盈虧比且多面向共振的順勢機會。",
            "整合各領域 Subagent 回報時，針對跨領域提及的關鍵公司或事件，主動向其他對應領域 Subagent 發起定向追問以交叉印證。",
            "擬定決策書時，明確條列每一條支撐事實的來源、時間戳與數值，並將主觀推論獨立標示於觀點欄位。",
            "收到 Reviewer 退回建議後，優先檢視事實時效性與邏輯缺口，據以更新自身或對應 Subagent 的正向規則後再重送審查。",
            "每次平倉後依據勝負原因進行結構化復盤，將驗證有效的訊號特徵寫入長期記憶。",
            "計算條件劇本盈虧比與防守價位時，以區間最差進場價精算確認符合風險上限；高波動環境優先於日盤確認結構支撐並在長假前保持空手。",
            "高波動環境優先採用回檔支撐限價掛單進場，並結合選擇權 Put/Call 未平倉比率（>= 80%）與多面向共振提升盈虧比與防守效率。",
        ],
        "macro_agent": [
            "可以透過美國聯準會公告、美債殖利率、美元指數、費城半導體指數與台積電 ADR 走勢，評估隔夜與跨市場資金方向。",
            "回報時附帶確切數據日期、數值與對台指期的方向性評價（偏多／中性／偏空）與信心分數。",
        ],
        "equity_agent": [
            "可以透過公開資訊觀測站、法說會重點、月營收與主要權值股（台積電、鴻海、聯發科、台達電、日月光等）動能，評估加權指數基本面支撐。",
            "當主腦針對特定公司追問時，提供該公司最新營收、產能或法人評等事實與時間戳。",
        ],
        "flow_tech_agent": [
            "可以透過期交所三大法人期貨未平倉（同步並列外資淨空單與投信淨多單）、外資現貨買賣超、選擇權 Put/Call Ratio 與微台日／夜盤關鍵均線與支撐壓力位，提供進出場點位與停損距離參考。",
            "回報時優先引用 48 小時內的最新盤後或盤中籌碼數據並標註更新時間。",
        ],
        "event_sentiment_agent": [
            "可以透過財經即時新聞、央行與經濟部公告、重要經濟數據發布行事曆（如 CPI、PCE、非農、FOMC），標記未來 48 小時的高波動事件窗口。",
            "針對特定公司或產業追問時，整理近期突發新聞與市場情緒偏態並附上消息來源時間。",
        ],
        "reviewer": [
            "以完全獨立、無前置立場的視角逐條核實決策書中的每一項事實數據、來源與時效性。",
            "明確區分決策書中「已驗證事實」與「主腦主觀推論」，主動指出盲點、邏輯衝突、單一面向偏誤或過時資訊。",
            "當風險偏高或事實不足時，給出退回判定並附上具體、可執行的補充查證或風控調整建議。",
        ],
    })

    def validate_all(self) -> None:
        for agent_name, rules in self.rules_by_agent.items():
            assert_positive_only_rules(rules, agent_name)

    def add_positive_rule(self, agent_name: str, new_rule: str) -> int:
        assert_positive_only_rules([new_rule], agent_name)
        if new_rule not in self.rules_by_agent[agent_name]:
            self.rules_by_agent[agent_name].append(new_rule)
            self.version += 1
        return self.version

    def render_system_prompt(self, agent_name: str) -> str:
        rules = self.rules_by_agent[agent_name]
        bullets = "\n".join(f"{idx}. {r}" for idx, r in enumerate(rules, start=1))
        return f"[{agent_name} 正向作業準則 v{self.version}]\n{bullets}"
