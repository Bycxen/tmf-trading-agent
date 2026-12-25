"""本機 LLM 推論路由器（支援三層額度代理 agent_run.py + Gemini REST API + 離線回退）。

路由優先序（--backend auto）：
1. tiered：若偵測到 ~/.agents/skills/tiered-agent-delegation/scripts/agent_run.py，
   優先走本機三層額度路由（優先吃 agy/pi 訂閱額度，不消耗 Gemini API 計費）。
2. gemini_api：若 .env 或環境變數已設定 GOOGLE_GEMINI_API_KEY / GEMINI_API_KEY，
   直接以 requests 呼叫 Gemini REST API。
3. offline：無可用模型時回退至規則引擎模式，確保腳本與風控測試隨時可執行。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

from finmind_client import load_local_env

DEFAULT_TIERED_SCRIPT = (
    Path.home() / ".agents" / "skills" / "tiered-agent-delegation" / "scripts" / "agent_run.py"
)
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def _unwrap_router_envelope(obj: Dict[str, Any]) -> Dict[str, Any]:
    """若 CLI（如 agy-gemini / agy-claude）回傳外層封包 {conversation_id, status, response: '...'}，自動解包內層 JSON。"""
    if (
        isinstance(obj, dict)
        and isinstance(obj.get("response"), str)
        and any(k in obj for k in ("conversation_id", "status", "usage", "num_turns"))
    ):
        return extract_json_object(obj["response"])
    return obj


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """從 LLM 回覆文字中穩健擷取第一個 JSON 物件（支援自動解包 agy 外層封包）。"""
    text = raw_text.strip()
    if not text:
        raise ValueError("LLM 回傳空白內容。")

    # 優先擷取 ```json ... ``` 區塊
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fenced:
        return _unwrap_router_envelope(json.loads(fenced.group(1)))

    # 嘗試直接解析
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return _unwrap_router_envelope(parsed)
    except json.JSONDecodeError:
        pass

    # 從第一個 { 到最後一個 } 擷取，若外層夾雜雜訊則逐一以 raw_decode 尋找合法 dict
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return _unwrap_router_envelope(parsed)
        except json.JSONDecodeError:
            decoder = json.JSONDecoder()
            idx = start
            while idx != -1 and idx < len(text):
                try:
                    obj, _ = decoder.raw_decode(text, idx)
                    if isinstance(obj, dict):
                        return _unwrap_router_envelope(obj)
                except json.JSONDecodeError:
                    pass
                idx = text.find("{", idx + 1)

    raise ValueError(f"無法從輸出解析 JSON：{text[:200]}")


class LocalLLMRouter:
    """統一封裝 tiered (agent_run.py)、gemini_api (REST) 與 offline 三種推論後端。"""

    def __init__(
        self,
        backend: str = "auto",
        *,
        gemini_model: Optional[str] = None,
        tiered_script: Optional[Path] = None,
        timeout_sec: int = 120,
    ) -> None:
        load_local_env()
        self.requested_backend = backend
        self.gemini_model = gemini_model or os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        self.tiered_script = tiered_script or DEFAULT_TIERED_SCRIPT
        self.timeout_sec = timeout_sec

    def has_tiered_router(self) -> bool:
        return self.tiered_script.exists()

    def get_gemini_api_key(self) -> str:
        return (
            os.environ.get("GOOGLE_GEMINI_API_KEY", "").strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
        )

    def resolve_backend(self) -> str:
        if self.requested_backend != "auto":
            return self.requested_backend
        if self.has_tiered_router():
            return "tiered"
        if self.get_gemini_api_key():
            return "gemini_api"
        return "offline"

    def generate_json_with_trace(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        task_size: str = "routine",
        label: str = "tmf-agent",
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        backend = self.resolve_backend()
        t0 = time.perf_counter()
        resolved_tier = backend
        resolved_model = self.gemini_model if backend == "gemini_api" else "tiered-auto"

        if backend == "tiered":
            raw, meta = self._call_tiered_with_meta(system_prompt, user_prompt, task_size=task_size, label=label)
            resolved_tier = meta.get("tier") or "tiered"
            resolved_model = meta.get("model") or "tiered-auto"
            parsed = extract_json_object(raw)
        elif backend == "gemini_api":
            raw = self._call_gemini_api(system_prompt, user_prompt, expect_json=True)
            parsed = extract_json_object(raw)
        else:
            raise RuntimeError("offline 模式不呼叫外部 LLM，請由呼叫端執行離線規則引擎。")

        elapsed = round(time.perf_counter() - t0, 2)
        trace = {
            "backend": backend,
            "tier": resolved_tier,
            "model": resolved_model,
            "task_size": task_size,
            "label": label,
            "duration_sec": elapsed,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "output": parsed,
        }
        return parsed, trace

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        task_size: str = "routine",
        label: str = "tmf-agent",
    ) -> Dict[str, Any]:
        parsed, _ = self.generate_json_with_trace(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_size=task_size,
            label=label,
        )
        return parsed

    def _call_tiered(self, system_prompt: str, user_prompt: str, *, task_size: str, label: str) -> str:
        raw, _ = self._call_tiered_with_meta(system_prompt, user_prompt, task_size=task_size, label=label)
        return raw

    def _call_tiered_with_meta(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        task_size: str,
        label: str,
    ) -> Tuple[str, Dict[str, str]]:
        if not self.has_tiered_router():
            raise FileNotFoundError(f"找不到三層路由腳本：{self.tiered_script}")

        combined_prompt = (
            f"{system_prompt} ; "
            f"任務輸入: {user_prompt} ; "
            "請嚴格僅輸出單一合法 JSON 物件，使用標準雙引號鍵值，並以 json 區塊包覆。"
        )
        # Windows cmd.exe 封裝會解析換行、管線與引號等特殊字元，轉為安全單行文字確保完整傳遞
        sanitized = combined_prompt.replace("\r", " ").replace("\n", " ")
        for ch, repl in (("|", " or "), ("&", " and "), ("<", " lt "), (">", " gt "), ("^", ""), ("`", ""), ("%", " pct "), ('"', "'")):
            sanitized = sanitized.replace(ch, repl)
        combined_prompt = re.sub(r"\s+", " ", sanitized).strip()
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".txt",
            encoding="utf-8",
            delete=False,
        ) as tmp:
            tmp.write(combined_prompt)
            tmp_path = Path(tmp.name)

        try:
            cmd = [
                sys.executable,
                str(self.tiered_script),
                "--prompt-file",
                str(tmp_path),
                "--mode",
                "review",
                "--no-report-contract",
                "--verbose",
                "--task-size",
                task_size,
                "--force-tier",
                "auto",
                "--label",
                label,
                "--timeout-sec",
                str(self.timeout_sec),
                "--workdir",
                str(Path(__file__).resolve().parent),
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_sec + 15,
                check=False,
            )
            if proc.returncode != 0:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
                raise RuntimeError(f"tiered 路由執行失敗 (code={proc.returncode}): {err_tail}")
            meta: Dict[str, str] = {}
            combined_meta_text = f"{proc.stderr or ''}\n{proc.stdout or ''}"
            m = re.search(r"Dispatching to ([^\s(]+)(?:\s*\(model=([^,\)]+))?", combined_meta_text)
            if m:
                meta["tier"] = m.group(1).strip()
                if m.group(2):
                    meta["model"] = m.group(2).strip()
            return proc.stdout, meta
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _call_gemini_api(self, system_prompt: str, user_prompt: str, *, expect_json: bool = True) -> str:
        api_key = self.get_gemini_api_key()
        if not api_key:
            raise RuntimeError("未設定 GOOGLE_GEMINI_API_KEY 或 GEMINI_API_KEY，無法呼叫 gemini_api。")

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.gemini_model}:generateContent"
        )
        body: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
        if expect_json:
            body["generationConfig"]["responseMimeType"] = "application/json"

        resp = requests.post(
            url,
            params={"key": api_key},
            json=body,
            timeout=self.timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates", [])
        if not candidates:
            raise RuntimeError(f"Gemini API 未回傳候選內容：{json.dumps(data, ensure_ascii=False)[:300]}")
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
