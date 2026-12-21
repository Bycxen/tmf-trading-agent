# TMF Trading Agent 實驗與架構演進紀錄（EXPERIMENTS.md）

本文件由「執行與創意總監」排程自動維護，記錄每一次針對微台（TMF）多 Agent 交易架構的假說發想、實驗對照、驗證結果與正式採納決策。

## 鐵律邊界（任何實驗均須遵守）
1. 所有給 LLM Agent 的規則維持**純正向表達**（`prompts.py`）。
2. 所有負向禁令、防追繳下限（每 10 萬限 1 口、維持率 >= 250%、含成本滑價單筆風險 <= 2.5%、盈虧比 >= 1.5、拓撲隔離）**硬鎖於 `guardrails.py`**，且每次提交前 `python test_guardrails.py` 必須全數通過。
3. 嚴禁將 `.env`、API Key、券商憑證、本機使用者名稱、本機絕對路徑、主機名稱或私人 Tailscale 網址納入版本控制或 commit 訊息；每次 push 前須執行隱私掃描確認無洩漏。

## Baseline v1.0（2026-12-21）
- **架構**：Hub-and-Spoke 多領域隔離 + 無上下文獨立 Reviewer + 硬風控閘門。
- **資料源**：FinMind API v4（TMF/TX 日夜盤、TX 三大法人期貨未平倉與日變動、全市場現貨三大法人、2330/2454/2308 價量與法人進出）。
- **推論路由**：`llm_router.py`（`tiered` → `gemini_api` → `offline`）。
- **本機自動化**：Windows 工作排程器（週一～五 08:30 / 15:40）+ 私人 Tailscale 監控儀表板（`dashboard_server.py`）。
- **待探索實驗方向**：
  - Exp-01：串接免費總經／美股夜盤資料源（如 Yahoo Finance / FRED / TAIFEX 選擇權 P/C Ratio），正式啟用即時循環中的 `macro_agent` 與 `event_sentiment_agent`。
  - Exp-02：在 `experiments/` 建立多模型／多參數 A/B 回測框架，比較不同停損倍數（ATR 動態停損 vs 固定點數）與正價差濾網對長期夏普比率的影響。
  - Exp-03：串接模擬帳本自動盯市（Mark-to-Market），讓 `run_live_cycle.py` 自動更新 `data/memory_store.json` 並累計真實日盤模擬損益曲線。

## 使用者待辦里程碑：串接真實期貨交易 API（微台 TMF）
- **狀態**：待使用者完成券商期貨開戶與 API 權限開通（首選：永豐金 Shioaji 或富邦 Fubon Neo API v2.5.0+）。
- **上線前檢核清單**：
  - [ ] 完成台灣期貨商開戶（永豐期貨或富邦期貨）並確認微台（TMF）交易權限與保證金入金（起始 NT$100,000）。
  - [ ] 完成線上簽署「期貨 API 風險預告書暨使用同意書」。
  - [ ] 建立 API Key / Secret Key（或 API 登入憑證），下載並妥善保存 CA 電子憑證（`.pfx`）於本機安全路徑（嚴禁提交至 Git）。
  - [ ] 於開盤日 08:00–20:00 完成券商模擬環境（`simulation=True`）期貨測試委託並通過審核。
  - [ ] 實作 `broker_adapter.py` 串接券商模擬環境跑滿至少 2 週零異常，再於 `guardrails.py` 加上「人工確認／實單開關（`LIVE_TRADING_ENABLED=false` 預設關閉）」後切換實單。

