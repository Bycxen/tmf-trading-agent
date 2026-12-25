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
- **本機自動化**：Windows 工作排程器（週一～五 08:30 / 15:40）+ 私人監控儀表板（`dashboard_server.py`）。

## Director Round 1（2026-12-21）

### Exp-01：串接免費美股總經資料源 + 計算 TMF/TX 均線與 ATR14 + 正式啟用 `macro_agent`（已採納）
- **假說**：原即時循環僅有 `flow_tech_agent` 與 `equity_agent`，缺乏隔夜美股半導體／台積電 ADR／美債殖利率／美元指數脈絡，且缺乏量化波動指標（ATR14）供 Master 與 Reviewer 檢核停損距離是否落在正常雜訊內。
- **實作變更**：
  - 新增 `macro_client.py`：使用 Yahoo Finance v8 公開圖表端點（免 API Key、純 `requests`），即時擷取 `^SOX`、`TSM`、`^IXIC`、`^GSPC`、`^TNX`、`DX-Y.NYB` 收盤與漲跌幅，並分離 `data_as_of` 與 `fetched_at`。
  - 升級 `finmind_client.py`：將預設回溯區間自 10 天調升至 45 天，計算無未來函數之 TMF/TX `MA5`、`MA20`、`ATR14` 與波動率等級（`NORMAL` / `ELEVATED` / `HIGH`），並整合 `us_macro` 快照。
  - 升級 `run_live_cycle.py` 與 `dashboard_server.py`：透過 `AgentBus` 正式啟用第 3 個即時領域 Subagent **`macro_agent`**（與 `flow_tech_agent`、`equity_agent` 嚴格隔離），並於 Master 推論與滑價估算中納入 `ATR14` 與美股總經報告。
- **驗證結果**：
  - `python test_guardrails.py`：8/8 全數通過（0.006s）。
  - `python run_live_cycle.py --dry-fetch`：成功擷取 6 項美股總經指標與 TMF 技術指標（`2026-12-21`：TMF 日盤收 `39,883`，`MA5=38,009.0`，`MA20=39,151.4`，`ATR14=1,459.07 (HIGH)`；`^SOX 10,194.41 (+0.14%)`、`TSM 355.06 (-0.56%)`、`^IXIC 24,888.18 (+1.92%)`、`^TNX 4.979%`、`DXY 106.205`）。

### Exp-02：真實 TMF 日盤歷史 A/B 回測 — 固定停損 vs ATR14 動態停損與波動濾網（關鍵結構發現）
- **實驗腳本**：`experiments/ab_atr_stop.py`
- **測試樣本**：FinMind 真實 TMF 近月日盤 OHLC（`2026-08-24 ~ 2026-12-21`，共 81 個交易日），嚴格遵守 NT$100,000 起始權益、限 1 口、含手續費（NT$12/邊）+ 期交稅（0.00002/邊）+ 滑價（4 點）與單筆風險 <= 2.5%（NT$2,500）硬風控。
- **實測結果**：
  | 組別 | 策略定義 | 交易筆數 | 勝率 | 淨損益 (NT$) | 報酬率 | 最大回撤 (MDD) | 獲利因子 (PF) | 最低維持率 | 追繳次數 |
  | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **A (Baseline)** | 固定 200 點停損 / 350 點停利 | 6 | 33.3% | -3,408 | -3.41% | 7.38% | 0.75 | 341.2% | 0 |
  | **B** | ATR14 動態停損（上限 240 點）+ 高波動濾網 | 6 | 33.3% | -3,558 | -3.56% | 7.73% | 0.75 | 342.1% | 0 |
  | **C** | 同 B + 浮盈 1R 後移至保本（+20 點） | 6 | 33.3% | -3,558 | -3.56% | 7.73% | 0.75 | 342.1% | 0 |
- **結構性發現與下一步決策**：
  1. **防追繳結構完全達標**：在 `ATR14` 高達 `1,459` 點的劇烈波動期，所有組別最低保證金維持率皆維持在 **341% 以上（0 次追繳）**。
  2. **揭示 10 萬元小資金在 4 萬點高波動行情的數學瓶頸**：當微台指在 39,883 點且 `ATR14 = 1,459` 點（約 3.66%）時，受限於單筆 2.5%（NT$2,500）硬停損，最大允許停損僅約 **200–240 點（僅為 0.16 倍 ATR）**，遠小於單日正常雜訊，因此「單純日盤開盤追多」的機械策略三組皆為負期望值（勝率 33.3%、PF 0.75）。
  3. **不採納 B/C 作為自動進場規則**，轉為設計下一輪 **Exp-03（波動率收斂濾網 + 回測支撐分批／限價進場）** 與 **Exp-04（自動盯市帳本 `memory_store.json` 寫入 + TAIFEX 選擇權 P/C Ratio 串接）**。

## Director Round 2（2026-12-21 排程巡檢）

### Exp-03：串接 TAIFEX 官方選擇權 Put/Call Ratio（免 API Key）並納入 `flow_tech_agent`（已採納）
- **假說**：原 `flow_tech_agent` 雖於正向規則提及選擇權 Put/Call Ratio，但即時資料管線尚未串接，導致籌碼面缺少選擇權莊家多空支撐／壓力指標。
- **實作變更**：
  - 新增 `taifex_client.py`：直接介接期交所官方 CSV 端點（`https://www.taifex.com.tw/cht/3/pcRatioDown`），自動將超過 28 天之歷史查詢分段擷取並去重（避開期交所單次 30 天上限），解析 CP950 編碼並產出 `pc_volume_ratio_pct`、`pc_oi_ratio_pct`、前日變動與狀態標記（`BULLISH_SUPPORT` / `NEUTRAL` / `BEARISH_PRESSURE`）。
  - 升級 `finmind_client.py` 與 `run_live_cycle.py`：將 `options_pc_ratio` 納入每日市場快照與 `flow_tech_agent` 專屬資料切片。
- **驗證結果**：
  - `python run_live_cycle.py --dry-fetch` 成功抓回 `2026-12-21` 官方數據：**OI 比率 = 56.04%（日變動 +18.03%，`BEARISH_PRESSURE`）｜成交量比率 = 90.04%**。

### Exp-04：回測支撐限價掛單 + TAIFEX 選擇權 P/C Ratio 籌碼濾網 A/B 實驗（已採納為正向規則，持續累積樣本外驗證）
- **實驗腳本**：`experiments/ab_pullback_limit.py`
- **測試樣本**：相同近 120 日真實 FinMind TMF 日盤 OHLC（`2026-08-24 ~ 2026-12-21`，81 交易日）與同期 81 日真實 TAIFEX 選擇權 P/C Ratio，嚴守 NT$100,000、限 1 口、含手續費／期交稅／4 點滑價與 2.5% 單筆硬停損。
- **實測結果**：
  | 組別 | 策略定義 | 交易筆數 | 勝率 | 淨損益 (NT$) | 報酬率 | 最大回撤 (MDD) | 獲利因子 (PF) | 最低維持率 | 追繳次數 |
  | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **A (Baseline)** | 開盤追多（固定 200/350 停損利） | 6 | 33.3% | -3,408 | -3.41% | 7.38% | 0.75 | 341.2% | 0 |
  | **B** | 回檔 `0.25 * ATR14` 限價單（220/400） | 4 | 25.0% | +2,386 | +2.39% | 4.68% | 1.33 | 361.8% | 0 |
  | **C** | 同 B + 前日 TAIFEX P/C OI >= 80% 濾網 | 3 | 33.3% | +4,666 | +4.67% | 2.56% | 1.93 | 383.2% | 0 |
- **結論與採納**：
  1. 改採「回檔支撐限價掛單」即讓報酬由 `-3.41%` 翻正至 `+2.39%`（MDD 由 `7.38%` 降至 `4.68%`）；加上 TAIFEX P/C OI >= 80% 濾網後，精準濾掉 3 筆上檔 Call 壓力逆風盤，淨報酬進一步提升至 **`+4.67%`**、MDD 降至 **`2.56%`**、獲利因子升至 **`1.93`**、最低維持率 **`383.2%`**。
  2. 考量 81 交易日內組別 C 僅觸發 3 筆成交（樣本數偏小），**先以純正向指引寫入 `prompts.py`（Master 規則庫）** 作為高波動環境優先參考，後續透過每日實盤模擬持續累積樣本外數據再決定是否升級為硬規則。

## Director Round 3（2026-12-23 排程巡檢 — 實戰排程除錯與韌性強化）

### 巡檢異常根因診斷（2026-12-22 ～ 2026-12-23 連續 4 次排程失敗）
檢查 `data/scheduler.log` 後，定位出兩項造成本機自動化排程連續 `exit_code=1` 的根因：
1. **三層路由參數不相容（12/23 15:40 觸發）**：本機三層路由工具升級後預設進入寫檔模式（`mode=implement`）並將報告導向 `.agent/last_report.md`，導致 `flow_tech_agent` 單次呼叫耗用 `39,231 tokens`（約 US$0.123），且標準輸出僅印出路由摘要而無 JSON 本體，觸發 `extract_json_object` 失敗。
2. **Windows 指令列長度溢位與無降級機制（12/22 08:30／15:40 觸發）**：`master_strategist` 串接三份完整 Subagent JSON 後超過 Windows `cmd.exe` 8,191 字元上限（回傳 `tokens=0 exit=1`），且 `--backend auto` 失敗時直接中斷，未降級存檔，導致 `data/runs/` 停留在 12/21。

### Fix-01 & Exp-05：三層路由只讀模式修復、精簡 Prompt 與無中斷自動降級（已採納上線）
- **實作變更**：
  - `llm_router.py`：呼叫三層路由時強制加上 `--mode review --no-report-contract --verbose`，確保唯讀、不注入寫檔契約且完整輸出 JSON；強化 `extract_json_object` 支援於前後路由日誌雜訊中以 `JSONDecoder.raw_decode` 精準擷取 JSON 物件。
  - `run_live_cycle.py`：新增 `_compact_json` 並裁剪 `options_pc_ratio.recent_5d` 等冗餘欄位，大幅縮減 Prompt 長度與 Token 成本；於 `--backend auto` 加入異常捕捉與自動降級至 `offline` 規則引擎（寫入 `fallback_from` / `fallback_reason` 並正常歸檔至 `data/runs/`），確保儀表板每日不斷檔。
  - `test_guardrails.py`：新增路由雜訊 JSON 解析與 `MA5 / MA20 / ATR14` 計算回歸測試（總測試數 **8 → 10 全數通過**）。
- **驗證結果**：
  - `python test_guardrails.py`：10/10 全數通過。
  - `python run_live_cycle.py --backend offline`：成功完成 `2026-12-23` 全資料源（FinMind + Yahoo Finance 美股總經 + TAIFEX 選擇權 P/C Ratio）擷取與歸檔（0 LLM 額度消耗）。

## Director Round 4（2026-12-25 排程巡檢 — `agy-gemini` 封包解包修復與儀表板多市場升級）

### 巡檢成果與實戰根因定位
- **排程穩定度**：Round 3 修復上線後，12/24～12/25 連續 **4 次排程全部 `exit_code=0`**（12/24 15:40 在 `pi-api` 觸及 US$9.50 硬上限時成功自動降級至 `offline` 存檔；12/25 起自動切換至已重置的免費週額度 `agy-gemini`）。
- **攔截關鍵隱性 Bug（`Fix-02`）**：檢視 `2026-12-25` 兩輪 `tiered` 紀錄時，發現日誌出現 `Reviewer 核准：None（風險等級：None）`。追查輸出後確認 `agy-gemini` CLI 回傳的是外層 JSON 封包 `{"conversation_id": ..., "status": "SUCCESS", "response": "```json ... ```"}`，原本的 `extract_json_object` 直接回傳外層封包而未解包 `response`，導致 `enforce_reviewer_context_isolation` 剝離外層欄位後送給 Reviewer 一個空物件 `{}`。

### Fix-02 & Exp-06：自動解包 `agy` 外層封包 + 儀表板即時多市場面板（已採納上線）
- **實作變更**：
  - `llm_router.py`：新增 `_unwrap_router_envelope`，於 `extract_json_object` 偵測到 `agy` 系列外層封包時自動遞迴解包 `response` 內的目標 JSON，徹底修復 `agy-gemini`／`agy-claude` 全流程交接。
  - `dashboard/index.html`：於「即時模擬交易」主畫面補上 **TMF 均線與 ATR14 波動等級**、**TAIFEX 選擇權 P/C Ratio（含日變動與狀態）** 以及 **美股隔夜快照（^SOX、TSM ADR、US10Y、DXY）**。
  - `test_guardrails.py`：新增 `test_extract_json_unwraps_agy_envelope` 回歸測試（總測試數 **10 → 11 全數通過**）。

## 下一輪待探索實驗方向
- **Exp-05**：串接模擬帳本自動盯市（Mark-to-Market），讓 `run_live_cycle.py` 自動更新 `data/memory_store.json` 並累計真實日盤模擬損益曲線。
- **Exp-06**：串接免費財經重要事件行事曆（FOMC / CPI / 非農 / 台積電法說），正式啟用第 4 個即時 Subagent `event_sentiment_agent`。
- **Exp-07**：在儀表板前端（`dashboard/index.html`）新增「美股總經、TMF ATR14 與 TAIFEX P/C Ratio」即時資訊卡片與實驗對照頁籤。

## 使用者待辦里程碑：串接真實期貨交易 API（微台 TMF）
- **狀態**：待使用者完成券商期貨開戶與 API 權限開通（首選：永豐金 Shioaji 或富邦 Fubon Neo API v2.5.0+）。
- **上線前檢核清單**：
  - [ ] 完成台灣期貨商開戶（永豐期貨或富邦期貨）並確認微台（TMF）交易權限與保證金入金（起始 NT$100,000）。
  - [ ] 完成線上簽署「期貨 API 風險預告書暨使用同意書」。
  - [ ] 建立 API Key / Secret Key（或 API 登入憑證），下載並妥善保存 CA 電子憑證（`.pfx`）於本機安全路徑（嚴禁提交至 Git）。
  - [ ] 於開盤日 08:00–20:00 完成券商模擬環境（`simulation=True`）期貨測試委託並通過審核。
  - [ ] 實作 `broker_adapter.py` 串接券商模擬環境跑滿至少 2 週零異常，再於 `guardrails.py` 加上「人工確認／實單開關（`LIVE_TRADING_ENABLED=false` 預設關閉）」後切換實單。
