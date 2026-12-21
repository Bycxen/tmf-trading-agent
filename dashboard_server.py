"""TMF 微台多 Agent 交易監控儀表板本機伺服器（零外部依賴，純標準函式庫）。

啟動方式：
    python dashboard_server.py --host 127.0.0.1 --port 8790
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
from dataclasses import asdict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

from config import RISK_LIMITS, TMF_SPEC
from guardrails import ALLOWED_CHANNELS
from llm_router import LocalLLMRouter
from prompts import RuleBook

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
RUNS_DIR = DATA_DIR / "runs"
DASHBOARD_HTML = BASE_DIR / "dashboard" / "index.html"
SCHEDULER_LOG = DATA_DIR / "scheduler.log"

_TRIGGER_LOCK = threading.Lock()
_TRIGGER_STATUS: Dict[str, Any] = {"running": False, "last_run_at": None, "last_result": None}


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _get_scheduler_status() -> Dict[str, Any]:
    tasks: List[Dict[str, Any]] = []
    try:
        ps = (
            "Get-ScheduledTask -TaskName 'TMF-Trading-*' -ErrorAction SilentlyContinue | "
            "ForEach-Object { $info = Get-ScheduledTaskInfo -TaskName $_.TaskName -ErrorAction SilentlyContinue; "
            "[PSCustomObject]@{ name=$_.TaskName; state=$_.State.ToString(); "
            "next_run=if($info.NextRunTime){$info.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss')}else{$null}; "
            "last_run=if($info.LastRunTime -and $info.LastRunTime.Year -gt 2000){$info.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss')}else{$null}; "
            "last_result=$info.LastTaskResult } } | ConvertTo-Json -Compress"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            check=False,
        )
        raw = proc.stdout.strip()
        if raw:
            parsed = json.loads(raw)
            tasks = parsed if isinstance(parsed, list) else [parsed]
    except Exception:  # noqa: BLE001
        tasks = []

    log_tail = ""
    if SCHEDULER_LOG.exists():
        lines = SCHEDULER_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        log_tail = "\n".join(lines[-30:])

    return {"tasks": tasks, "log_tail": log_tail}


def _load_all_live_runs() -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    seen_ids = set()

    if RUNS_DIR.exists():
        for p in sorted(RUNS_DIR.glob("*.json"), reverse=True):
            obj = _read_json(p)
            if isinstance(obj, dict):
                rid = obj.get("run_id") or p.stem
                obj.setdefault("run_id", rid)
                obj.setdefault("mode", "live_sim")
                seen_ids.add(rid)
                runs.append(obj)

    latest = _read_json(DATA_DIR / "latest_live_cycle.json")
    if isinstance(latest, dict):
        rid = latest.get("run_id") or latest.get("decision_draft", {}).get("decision_id") or "latest_live_cycle"
        if rid not in seen_ids:
            latest.setdefault("run_id", rid)
            latest.setdefault("mode", "live_sim")
            latest.setdefault("timestamp", latest.get("decision_draft", {}).get("timestamp"))
            # 若為早期尚未含 agent_traces 的紀錄，自動由欄位合成 I/O 檢視結構
            if not latest.get("agent_traces"):
                traces = []
                subs = latest.get("subagent_reports", {})
                if "flow_tech_agent" in subs:
                    traces.append({
                        "agent": "flow_tech_agent",
                        "role": "subagent",
                        "task": "期貨日夜盤結構、三大法人期貨未平倉與全市場現貨籌碼分析",
                        "tier": latest.get("backend_used", "tiered"),
                        "model": "gemini-helium (tiered)",
                        "duration_sec": None,
                        "input": {"source": "FinMind futures + institutional OI"},
                        "output": subs["flow_tech_agent"],
                    })
                if "equity_agent" in subs:
                    traces.append({
                        "agent": "equity_agent",
                        "role": "subagent",
                        "task": "台積電／聯發科／台達電權值股動能與法人進出分析",
                        "tier": latest.get("backend_used", "tiered"),
                        "model": "gemini-helium (tiered)",
                        "duration_sec": None,
                        "input": {"source": "FinMind leader stocks 2330/2454/2308"},
                        "output": subs["equity_agent"],
                    })
                if "macro_agent" in subs:
                    traces.append({
                        "agent": "macro_agent",
                        "role": "subagent",
                        "task": "美股費半／台積電 ADR／美債殖利率／美元指數隔夜跨市場方向判讀",
                        "tier": latest.get("backend_used", "tiered"),
                        "model": "gemini-helium (tiered)",
                        "duration_sec": None,
                        "input": {"source": "Yahoo Finance US macro"},
                        "output": subs["macro_agent"],
                    })
                if latest.get("decision_draft"):
                    traces.append({
                        "agent": "master_strategist",
                        "role": "master",
                        "task": "跨領域事實整合、最差進場價風控精算與波段決策擬定",
                        "tier": latest.get("backend_used", "tiered"),
                        "model": "gemini-helium (tiered)",
                        "duration_sec": None,
                        "input": {"account": latest.get("account"), "subagents": list(subs.keys())},
                        "output": latest["decision_draft"],
                    })
                if latest.get("reviewer_verdict"):
                    traces.append({
                        "agent": "independent_reviewer",
                        "role": "reviewer",
                        "task": "無上下文獨立事實核實、區分事實與觀點、盲點與風控審查",
                        "tier": latest.get("backend_used", "tiered"),
                        "model": "gemini-helium (tiered)",
                        "duration_sec": None,
                        "input": {"isolated_decision_draft": latest.get("decision_draft", {}).get("decision_id")},
                        "output": latest["reviewer_verdict"],
                    })
                latest["agent_traces"] = traces
            runs.insert(0, latest)

    return runs[:40]


def _build_topology_payload(live_runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    rulebook = RuleBook()
    router = LocalLLMRouter("auto")
    resolved_backend = router.resolve_backend()

    latest_models: Dict[str, Dict[str, Any]] = {}
    if live_runs:
        for tr in live_runs[0].get("agent_traces", []):
            latest_models[tr.get("agent", "")] = {
                "tier": tr.get("tier"),
                "model": tr.get("model"),
                "duration_sec": tr.get("duration_sec"),
            }

    default_model_label = (
        "tiered (agy-gemini -> agy-claude -> pi-api/gemini-helium)"
        if resolved_backend == "tiered"
        else (router.gemini_model if resolved_backend == "gemini_api" else "offline-rules")
    )

    nodes = [
        {
            "id": "master_strategist",
            "label": "Master Strategist 主腦",
            "role": "master",
            "active_in_live": True,
            "task": "統籌各領域 Subagent 報告、發起跨領域實體定向追問、計算最差進場價盈虧比並擬定波段決策，遭退回時負責更新正向規則。",
            "model": latest_models.get("master_strategist", {}).get("model") or default_model_label,
            "tier": latest_models.get("master_strategist", {}).get("tier") or resolved_backend,
            "rules": rulebook.rules_by_agent.get("master", []),
        },
        {
            "id": "flow_tech_agent",
            "label": "Flow & Tech 籌碼技術",
            "role": "subagent",
            "active_in_live": True,
            "task": "分析 TMF/TX 日夜盤高低收價、三大法人期貨未平倉（外資空單 vs 投信多單）與全市場現貨三大法人買賣超。",
            "model": latest_models.get("flow_tech_agent", {}).get("model") or default_model_label,
            "tier": latest_models.get("flow_tech_agent", {}).get("tier") or resolved_backend,
            "rules": rulebook.rules_by_agent.get("flow_tech_agent", []),
        },
        {
            "id": "equity_agent",
            "label": "Equity 權值股基本面",
            "role": "subagent",
            "active_in_live": True,
            "task": "追蹤台積電（2330）、聯發科（2454）、台達電（2308）價量結構與法人買賣超，評估加權指數核心支撐。",
            "model": latest_models.get("equity_agent", {}).get("model") or default_model_label,
            "tier": latest_models.get("equity_agent", {}).get("tier") or resolved_backend,
            "rules": rulebook.rules_by_agent.get("equity_agent", []),
        },
        {
            "id": "macro_agent",
            "label": "Macro 總經隔夜",
            "role": "subagent",
            "active_in_live": True,
            "task": "串接 Yahoo Finance 免費端點追蹤費半(^SOX)、台積電 ADR(TSM)、NASDAQ、S&P 500、美債殖利率(^TNX)與美元指數(DXY)隔夜方向。",
            "model": latest_models.get("macro_agent", {}).get("model") or default_model_label,
            "tier": latest_models.get("macro_agent", {}).get("tier") or resolved_backend,
            "rules": rulebook.rules_by_agent.get("macro_agent", []),
        },
        {
            "id": "event_sentiment_agent",
            "label": "Event 事件情緒",
            "role": "subagent",
            "active_in_live": False,
            "task": "監控 CPI/PCE/FOMC 與重大休市窗口、突發財經新聞與市場情緒偏態（目前於回測劇本啟用）。",
            "model": "simulation-provider / ready",
            "tier": "backtest",
            "rules": rulebook.rules_by_agent.get("event_sentiment_agent", []),
        },
        {
            "id": "independent_reviewer",
            "label": "Context-Free Reviewer 獨立審查官",
            "role": "reviewer",
            "active_in_live": True,
            "task": "強制經 enforce_reviewer_context_isolation 剝離脈絡後，獨立核實事實與時效、分離事實與觀點，退回高風險決策並提改善建議。",
            "model": latest_models.get("independent_reviewer", {}).get("model") or default_model_label,
            "tier": latest_models.get("independent_reviewer", {}).get("tier") or resolved_backend,
            "rules": rulebook.rules_by_agent.get("reviewer", []),
        },
        {
            "id": "hard_guardrails",
            "label": "Hard Guardrails 硬風控閘門",
            "role": "script_guardrail",
            "active_in_live": True,
            "task": "100% 程式碼硬鎖所有負向禁令：每 10 萬限 1 口、維持率 >= 250%、含成本滑價風險 <= 2.5%、盈虧比 >= 1.5、禁止跳過 Reviewer。",
            "model": "Deterministic Python (guardrails.py)",
            "tier": "hard-coded",
            "rules": [
                "每滿 NT$100,000 權益上限 1 口（保證零追繳結構）",
                "預估保證金維持率硬下限 >= 250%（期交所追繳線 100%）",
                "單筆停損風險（含手續費、期交稅與滑價）<= 權益 2.5%",
                "盈虧比（R:R）硬下限 >= 1.5，單日虧損熔斷 4%，連虧 3 筆冷卻",
                "拓撲硬鎖：禁止 Subagent 互聯、禁止 Reviewer 接觸 Subagent",
            ],
        },
    ]

    return {
        "rulebook_version": rulebook.version,
        "resolved_backend": resolved_backend,
        "allowed_channels": [f"{a} -> {b}" for a, b in sorted(ALLOWED_CHANNELS)],
        "blocked_channels": ["subagent -> subagent", "reviewer -> subagent", "subagent -> reviewer"],
        "nodes": nodes,
    }


def _trigger_background_run(backend: str, dry_fetch: bool) -> Dict[str, Any]:
    if not _TRIGGER_LOCK.acquire(blocking=False):
        return {"ok": False, "message": "目前已有排程或手動任務執行中，請稍候再試。"}

    def _worker() -> None:
        _TRIGGER_STATUS["running"] = True
        try:
            cmd = [sys.executable, str(BASE_DIR / "run_live_cycle.py")]
            if dry_fetch:
                cmd.append("--dry-fetch")
            else:
                cmd.extend(["--backend", backend])
            env = {**dict(**__import__("os").environ), "PYTHONIOENCODING": "utf-8"}
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
            _TRIGGER_STATUS["last_run_at"] = datetime.now().isoformat(timespec="seconds")
            _TRIGGER_STATUS["last_result"] = {
                "exit_code": proc.returncode,
                "stdout_tail": (proc.stdout or "")[-800:],
                "stderr_tail": (proc.stderr or "")[-400:],
            }
        except Exception as exc:  # noqa: BLE001
            _TRIGGER_STATUS["last_run_at"] = datetime.now().isoformat(timespec="seconds")
            _TRIGGER_STATUS["last_result"] = {"exit_code": -1, "error": str(exc)}
        finally:
            _TRIGGER_STATUS["running"] = False
            _TRIGGER_LOCK.release()

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "已於背景啟動任務，完成後頁面將自動刷新。"}


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            if not DASHBOARD_HTML.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "dashboard/index.html not found")
                return
            html = DASHBOARD_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/state":
            live_runs = _load_all_live_runs()
            payload = {
                "server_time": datetime.now().isoformat(timespec="seconds"),
                "tmf_spec": asdict(TMF_SPEC),
                "risk_limits": asdict(RISK_LIMITS),
                "topology": _build_topology_payload(live_runs),
                "latest_finmind": _read_json(DATA_DIR / "latest_finmind_snapshot.json"),
                "simulation": _read_json(DATA_DIR / "simulation_report.json"),
                "memory_store": _read_json(DATA_DIR / "memory_store.json"),
                "live_runs": live_runs,
                "real_trading": {
                    "broker_connected": False,
                    "broker_name": "尚未串接券商實單 API（支援未來擴充 Shioaji / 富邦 Neo）",
                    "equity_twd": 0,
                    "open_positions": [],
                    "closed_trades": [],
                },
                "scheduler": _get_scheduler_status(),
                "trigger_status": _TRIGGER_STATUS,
            }
            self._send_json(payload)
            return

        if parsed.path == "/api/health":
            self._send_json({"ok": True, "time": datetime.now().isoformat(timespec="seconds")})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/trigger":
            qs = parse_qs(parsed.query)
            mode = (qs.get("mode") or ["dry_fetch"])[0]
            if mode == "dry_fetch":
                res = _trigger_background_run("offline", dry_fetch=True)
            elif mode in ("auto", "tiered", "gemini_api", "offline"):
                res = _trigger_background_run(mode, dry_fetch=False)
            else:
                self._send_json({"ok": False, "message": f"不支援的模式：{mode}"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._send_json(res)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def main() -> None:
    parser = argparse.ArgumentParser(description="TMF Multi-Agent Trading Dashboard Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"TMF Trading Dashboard running at http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
