"""兼容旧版 maa_bridge.py (maa-astrbot) 的本地 HTTP 适配层。

让现有的 astrbot_plugin_maa_llm (默认连接 http://127.0.0.1:39001)
0 行代码修改即可切换到新版 App 内置 CLI API：
  - 免 Root 读写 DataStore
  - 免 am force-stop 重启 App
  - 免 30 秒倒计时 & uiautomator 点按钮
  - 新增支持 /copilot、/raw、/screenshot 增强接口
"""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from maameow_cli.client import MeowClient
from maameow_cli.config import TargetConfig
from maameow_cli.transport import ApiError, TransportError


def _translate_status(v1_status: dict[str, Any]) -> dict[str, Any]:
    running = bool(v1_status.get("running"))
    tasks = v1_status.get("tasks") or []
    active_task = next((t for t in tasks if t.get("status") == "IN_PROGRESS"), None)
    if active_task is None and tasks:
        active_task = tasks[-1]
    logs = v1_status.get("recentLogs") or []
    last_err = ""
    for item in reversed(logs):
        if str(item.get("level", "")).upper() == "ERROR":
            last_err = str(item.get("content") or "")[:240]
            break
    last_ts = int(logs[-1].get("timestampMillis") or 0) if logs else 0
    age_sec = max(0.0, time.time() - last_ts / 1000.0) if last_ts > 0 else (0.0 if running else 99999.0)
    vd = int(v1_status.get("backgroundDisplayId") or -1)

    return {
        "ok": True,
        "app_running": True,
        "virtual_displays": [vd] if vd > 0 else [],
        "task_running": running,
        "log_age_sec": round(age_sec, 1),
        "current": {
            "taskchain": (active_task or {}).get("taskChain", ""),
            "subtask": (active_task or {}).get("displayName", ""),
            "what": "",
            "error": last_err,
        },
        "recent_events": [str(item.get("content") or "")[:80] for item in logs[-8:]],
        "main_screen_untouched": v1_status.get("runMode") == "BACKGROUND",
        "backend": "maameow-cli-v1",
    }


def _translate_capabilities(v1_caps: dict[str, Any]) -> dict[str, Any]:
    types = []
    for t in v1_caps.get("taskTypes") or []:
        fields = {k: str(v.get("type", "any")) for k, v in (t.get("fields") or {}).items()}
        types.append(
            {
                "type": t.get("type", ""),
                "full_type": t.get("fullType", ""),
                "fields": fields,
            }
        )
    return {
        "ok": True,
        "task_types": types,
        "recent_results": {"OperBoxInfo": 1, "DepotInfo": 1},
        "raw_task_types": [r.get("value") for r in (v1_caps.get("rawTaskTypes") or [])],
        "note": "由 maameow-cli 兼容桥代理：免 Root、免 force-stop、无 30s 倒计时；支持 /run /copilot /raw /screenshot",
    }


def _translate_profiles(v1_profiles: dict[str, Any]) -> dict[str, Any]:
    out = []
    for p in v1_profiles.get("profiles") or []:
        out.append(
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "active": bool(p.get("active")),
                "tasks": [t.get("name") or t.get("type") or "" for t in (p.get("tasks") or [])],
            }
        )
    return {"ok": True, "profiles": out}


def _translate_result(client: MeowClient, what: str) -> dict[str, Any]:
    key = what.strip().lower()
    if key in ("operboxinfo", "operbox", "operators"):
        box = client.get_operbox()
        data = box.get("data") or {}
        owned = data.get("owned") or []
        return {
            "ok": bool(box.get("hasSynced") or owned),
            "what": what,
            "data": {"details": {"own_opers": owned, "not_owned": data.get("notOwned") or []}},
        }
    if key in ("depotinfo", "depot"):
        depot = client.get_depot()
        data = depot.get("data") or {}
        items = data.get("items") or {}
        return {
            "ok": bool(depot.get("hasSynced") or items),
            "what": what,
            "data": {"details": {"items": items}},
        }
    return {
        "ok": False,
        "what": what,
        "error": f"当前直接结构化结果支持 OperBoxInfo / DepotInfo；其余事件请查看 /log ({what})",
    }


def make_compat_server(
    target: TargetConfig,
    *,
    listen_host: str = "127.0.0.1",
    listen_port: int = 39001,
) -> ThreadingHTTPServer:
    """构造兼容旧版 maa_bridge.py 的 ThreadingHTTPServer（便于主程序和单元测试复用）。"""

    class CompatHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            pass

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}

        def _handle_err(self, exc: Exception) -> None:
            if isinstance(exc, ApiError):
                self._send_json(exc.status, {"ok": False, "error": str(exc), "upstream": exc.payload})
            elif isinstance(exc, TransportError):
                self._send_json(503, {"ok": False, "error": str(exc)})
            else:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def _proxy_v1(self, method: str, path: str, query_str: str, body: dict[str, Any] | None = None) -> None:
            qs = {k: v[0] for k, v in parse_qs(query_str).items() if v}
            with MeowClient(target) as client:
                if method == "GET" and path == "/api/v1/screenshot":
                    data, ctype = client.transport.request_bytes("GET", path, query=qs)
                    self._send_bytes(200, ctype, data)
                    return
                res = client.transport.request_json(method, path, query=qs, body=body, timeout=180.0)
                self._send_json(200, res)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path.startswith("/api/v1/"):
                    return self._proxy_v1("GET", path, parsed.query)
                if path == "/ping":
                    return self._send_json(200, {"ok": True, "pong": time.time(), "backend": "maameow-cli"})
                with MeowClient(target) as client:
                    if path == "/status":
                        return self._send_json(200, _translate_status(client.status()))
                    if path == "/profiles":
                        return self._send_json(200, _translate_profiles(client.list_profiles()))
                    if path == "/capabilities":
                        return self._send_json(200, _translate_capabilities(client.capabilities()))
                    if path == "/log":
                        tail = int((qs.get("tail") or ["150"])[0])
                        logs = client.get_logs(tail=tail).get("logs") or []
                        text = "\n".join(f"[{x.get('time', '')}] [{x.get('level', '')}] {x.get('content', '')}" for x in logs)
                        return self._send_json(200, {"ok": True, "log": text})
                    if path == "/result":
                        what = (qs.get("what") or [""])[0]
                        if not what:
                            return self._send_json(
                                400,
                                {"ok": False, "error": "需要 what 参数，例如 what=OperBoxInfo", "recent": {"OperBoxInfo": 1, "DepotInfo": 1}},
                            )
                        return self._send_json(200, _translate_result(client, what))
                    if path == "/screenshot":
                        img = client.screenshot()
                        return self._send_bytes(200, "image/jpeg", img)
                self._send_json(404, {"ok": False, "error": "unknown"})
            except Exception as exc:
                self._handle_err(exc)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()
            try:
                if path.startswith("/api/v1/"):
                    return self._proxy_v1("POST", path, parsed.query, body)
                with MeowClient(target) as client:
                    if path == "/run":
                        tasks = body.get("tasks") or []
                        profile = body.get("profile") or body.get("profileId")
                        if tasks:
                            res = client.run_tasks(
                                tasks,
                                client_type=body.get("client") or body.get("clientType"),
                                force=bool(body.get("force", True)),
                                label=body.get("name") or None,
                            )
                        elif profile:
                            res = client.run_profile(profile, force=bool(body.get("force", True)))
                        else:
                            return self._send_json(400, {"ok": False, "error": "tasks 或 profile 不能为空"})
                        return self._send_json(
                            200,
                            {
                                "ok": bool(res.get("ok")),
                                "profile_id": res.get("profileId", ""),
                                "name": body.get("name", "cli-run"),
                                "app_ready": True,
                                "skip_countdown": {"skipped": True, "reason": "native_no_countdown"},
                                "append_errors": [],
                                "tasks": res.get("tasks") or [],
                                "warnings": res.get("warnings") or [],
                            },
                        )
                    if path == "/stop":
                        res = client.stop(close_game=bool(body.get("close_game", False)))
                        return self._send_json(200, res)
                    if path == "/copilot":
                        res = client.run_copilot(
                            code=str(body.get("code") or ""),
                            raw_json=str(body.get("json") or ""),
                            client_type=body.get("client") or body.get("clientType"),
                            loop_times=body.get("loop_times") or body.get("loopTimes"),
                            force=bool(body.get("force", False)),
                        )
                        return self._send_json(200, res)
                    if path == "/raw":
                        res = client.run_raw(
                            str(body.get("type") or ""),
                            body.get("params") or {},
                            client_type=body.get("client") or body.get("clientType"),
                            force=bool(body.get("force", False)),
                        )
                        return self._send_json(200, res)
                self._send_json(404, {"ok": False, "error": "unknown"})
            except Exception as exc:
                self._handle_err(exc)

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/v1/"):
                return self._send_json(404, {"ok": False, "error": "unknown"})
            try:
                self._proxy_v1("PATCH", parsed.path, parsed.query, self._read_json_body())
            except Exception as exc:
                self._handle_err(exc)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/v1/"):
                return self._send_json(404, {"ok": False, "error": "unknown"})
            try:
                self._proxy_v1("DELETE", parsed.path, parsed.query)
            except Exception as exc:
                self._handle_err(exc)

    return ThreadingHTTPServer((listen_host, listen_port), CompatHandler)
