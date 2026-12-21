# TMF 微型臺指期貨多 Agent 模擬交易架構

以新台幣 10 萬元為起點的微型臺指期貨（TMF）長期穩健模擬交易框架，完整實作：
- **Hub-and-Spoke 多領域隔離**：Subagent 之間禁止互通，僅透過 `AgentBus` 向主腦回報並接受跨領域定向追問。
- **無上下文獨立 Reviewer**：送審前經 `enforce_reviewer_context_isolation` 剝離對話歷史，僅與主腦雙向溝通。
- **正負向規則分離**：所有 LLM Agent Prompt 均為純正向準則（`prompts.py`）；所有負向禁令、防追繳下限（維持率 >= 250%、每 10 萬最多 1 口、單筆停損 <= 2.5%、盈虧比 >= 1.5）硬鎖於 `guardrails.py`。
- **FinMind 免費台股／期貨資料串接**：`finmind_client.py` 直接透過 `requests` 呼叫 FinMind API v4（免額外安裝套件），擷取 TMF/TX 日夜盤、三大法人期貨未平倉與權值股（2330/2454/2308）數據。
- **雙軌本機 LLM 推論路由**：`llm_router.py` 支援 `--backend auto`（自動優先走本機三層額度路由 `tiered`，其次 `gemini_api`，最後 `offline`）。

## 檔案結構

- `config.py`：TMF 契約規格（NT$10/點、原始保證金 NT$35,050、維持保證金 NT$26,900）與硬風控常數。
- `guardrails.py`：硬鎖風控、通訊拓撲隔離、Reviewer 無上下文隔離與正向規則檢查。
- `prompts.py`：純正向規則庫（含動態版本升級）。
- `agents.py`：`AgentBus`、領域 `DomainSubagent`、`ContextFreeReviewer` 與 `MasterStrategist`。
- `simulator.py` / `memory_review.py` / `run_simulation.py`：離線歷史劇本模擬與戰後復盤記憶引擎。
- `finmind_client.py`：FinMind API v4 免費台股／台指期貨資料擷取器與輕量 `.env` 載入器。
- `llm_router.py`：支援本機三層路由（`agent_run.py`）與 Gemini REST API 的推論路由器。
- `run_live_cycle.py`：即時資料擷取與多 Agent 決策循環 CLI 入口。
- `test_guardrails.py`：8 項核心防追繳、拓撲隔離與正向規則單元測試。

## 快速開始（Windows PowerShell）

```powershell
cd path\to\tmf-trading-agent

# 1. 執行硬風控與隔離測試（8/8）
python test_guardrails.py

# 2. 執行離線劇本模擬
python run_simulation.py

# 3. 僅抓 FinMind 真實盤後資料（免 API Key，0 LLM 呼叫）
python run_live_cycle.py --dry-fetch

# 4. 執行完整多 Agent 即時循環（自動優先使用本機三層路由 tiered）
python run_live_cycle.py --backend auto

# 5. 若要改走 Gemini REST API，先複製 .env.example 為 .env 並填入 GOOGLE_GEMINI_API_KEY
Copy-Item .env.example .env
python run_live_cycle.py --backend gemini_api
```
