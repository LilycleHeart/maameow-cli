"""端到端测试 maameow_cli 客户端、命令行子命令、SSE 流、截图与 ADB 隧道逻辑。"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlparse

from maameow_cli.cli import main as cli_main
from maameow_cli.config import TargetConfig
from maameow_cli.transport import ApiError, MeowTransport

MOCK_TOKEN = "test-secret-token-1234567890"
FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class MockState:
    def __init__(self) -> None:
        self.last_requests: list[tuple[str, str, Any]] = []
        self.run_mode = "BACKGROUND"
        self.mute = False
        self.profiles = [
            {
                "id": "prof-1",
                "name": "日常配置",
                "active": True,
                "runDurationLimitMinutes": None,
                "tasks": [{"id": "n1", "name": "开始唤醒", "type": "WakeUp"}, {"id": "n2", "name": "理智作战", "type": "Fight"}],
            }
        ]
        self.schedules = [
            {
                "id": "sch-1",
                "name": "早班日常",
                "enabled": True,
                "scheduleType": "FIXED_TIME",
                "profileId": "prof-1",
                "nextTrigger": "2026-12-22T08:00+08:00",
                "lastResult": "SUCCESS",
            }
        ]


def start_mock_server() -> tuple[ThreadingHTTPServer, threading.Thread, MockState]:
    state = MockState()

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            pass

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self, path: str, qs: dict[str, list[str]]) -> bool:
            if path == "/api/v1/health":
                return True
            auth = self.headers.get("Authorization", "")
            tok = auth[7:].strip() if auth.startswith("Bearer ") else (qs.get("token") or [""])[0]
            if tok != MOCK_TOKEN:
                self._send_json(401, {"ok": False, "code": "unauthorized", "error": "invalid token"})
                return False
            return True

        def _read_body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth(path, qs):
                return
            state.last_requests.append(("GET", path, qs))

            if path == "/api/v1/health":
                return self._send_json(200, {"ok": True, "protocol": "v1", "versionName": "0.30.2"})
            if path == "/api/v1/doctor":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "appVersion": "0.30.2",
                        "appVersionCode": 302,
                        "maaCoreVersion": "v6.23.5",
                        "resourceVersion": "2026-12-20",
                        "runMode": state.run_mode,
                        "configuredBackend": "SHIZUKU",
                        "connectedBackend": "SHIZUKU",
                        "remoteState": "CONNECTED",
                        "remoteConnected": True,
                        "executionState": "IDLE",
                        "activeProfileId": "prof-1",
                        "activeClientType": "Bilibili",
                        "rootDir": "/sdcard/Android/data/com.aliothmoon.maameow/files/Maa",
                        "installedClients": {"Bilibili": {"packageName": "com.hypergryph.arknights.bilibili", "installed": True}},
                    },
                )
            if path == "/api/v1/status":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "state": "IDLE",
                        "running": False,
                        "runMode": state.run_mode,
                        "remoteState": "CONNECTED",
                        "connectedBackend": "SHIZUKU",
                        "backgroundDisplayId": 2,
                        "backgroundDisplayPackage": "com.hypergryph.arknights.bilibili",
                        "activeProfileId": "prof-1",
                        "activeProfileName": "日常配置",
                        "clientType": "Bilibili",
                        "tasks": [{"taskId": 1, "taskChain": "Fight", "status": "COMPLETED", "displayName": "理智作战"}],
                        "recentLogs": [
                            {"id": 10, "timestampMillis": int(time.time() * 1000), "time": "21:40:00", "level": "MESSAGE", "content": "作战完成"}
                        ],
                    },
                )
            if path == "/api/v1/capabilities":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "protocol": "v1",
                        "taskTypes": [
                            {
                                "enum": "COMBAT",
                                "type": "Fight",
                                "fullType": "com.aliothmoon.maameow.data.model.FightConfig",
                                "displayName": "理智作战",
                                "fields": {
                                    "stage1": {"type": "string", "default": "1-7"},
                                    "maxTimes": {"type": "integer", "default": 5},
                                    "useMedicine": {"type": "boolean", "default": False},
                                },
                            }
                        ],
                        "rawTaskTypes": [{"enum": "RECRUIT", "value": "Recruit"}, {"enum": "CUSTOM", "value": "Custom"}],
                        "clients": [{"clientType": "Bilibili", "packageName": "com.hypergryph.arknights.bilibili"}],
                    },
                )
            if path == "/api/v1/profiles":
                return self._send_json(200, {"ok": True, "activeProfileId": "prof-1", "profiles": state.profiles})
            if path == "/api/v1/profiles/prof-1":
                return self._send_json(200, {"ok": True, "profile": state.profiles[0]})
            if path == "/api/v1/copilot/search":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "page": 1,
                        "total": 1,
                        "hasNext": False,
                        "items": [{"id": 12345, "code": "prts://12345", "uploader": "doctor", "views": 999, "like": 88, "stageName": "12-17", "title": "挂机作业"}],
                    },
                )
            if path == "/api/v1/data/operbox":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "profileId": "prof-1",
                        "hasSynced": True,
                        "ownedCount": 2,
                        "notOwnedCount": 1,
                        "data": {
                            "owned": [
                                {"id": "char_002_amiya", "name": "阿米娅", "rarity": 5, "elite": 2, "level": 80, "potential": 6, "own": True},
                                {"id": "char_4087_ines", "name": "伊内丝", "rarity": 6, "elite": 2, "level": 90, "potential": 1, "own": True},
                            ],
                            "notOwned": [],
                        },
                    },
                )
            if path == "/api/v1/data/depot":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "profileId": "prof-1",
                        "hasSynced": True,
                        "itemCount": 2,
                        "data": {"items": {"30012": 180, "30062": 42}},
                    },
                )
            if path == "/api/v1/logs":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "state": "IDLE",
                        "lastId": 10,
                        "logs": [{"id": 10, "time": "21:40:00", "level": "MESSAGE", "content": "作战完成"}],
                    },
                )
            if path == "/api/v1/screenshot":
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(FAKE_JPEG)))
                self.end_headers()
                self.wfile.write(FAKE_JPEG)
                return
            if path == "/api/v1/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                frames = [
                    ("snapshot", {"state": "RUNNING", "running": True, "lastLogId": 10}),
                    ("log", {"id": 11, "time": "21:40:05", "level": "MESSAGE", "content": "开始作战 1-7"}),
                    ("state", {"state": "IDLE", "running": False}),
                ]
                for ev_name, payload in frames:
                    chunk = f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                return
            if path == "/api/v1/schedules":
                return self._send_json(200, {"ok": True, "schedules": state.schedules})
            if path == "/api/v1/resource/status":
                return self._send_json(200, {"ok": True, "currentVersion": "2026-12-20", "updateSource": "GITHUB", "process": {"state": "IDLE"}})
            if path == "/api/v1/overrides/tasks":
                return self._send_json(200, {"ok": True, "enabled": True, "path": "/tmp/tasks.json", "keyCount": 0, "tasks": {}})
            if path == "/api/v1/settings":
                return self._send_json(200, {"ok": True, "runMode": state.run_mode, "muteOnGameLaunch": state.mute})

            self._send_json(404, {"ok": False, "code": "not_found", "error": path})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth(path, qs):
                return
            body = self._read_body()
            state.last_requests.append(("POST", path, body))

            if path == "/api/v1/run":
                return self._send_json(200, {"ok": True, "started": True, "mode": "adhoc", "profileId": "prof-1", "taskCount": 2, "tasks": ["WakeUp", "Fight"], "warnings": []})
            if path == "/api/v1/raw":
                return self._send_json(200, {"ok": True, "started": True, "clientType": "Bilibili", "tasks": [body.get("type", "Recruit")]})
            if path == "/api/v1/stop":
                return self._send_json(200, {"ok": True, "result": "STOPPED", "closeGame": bool(body.get("closeGame"))})
            if path == "/api/v1/profiles":
                return self._send_json(201, {"ok": True, "id": "prof-2", "name": body.get("name") or "配置 2"})
            if path.endswith("/switch"):
                return self._send_json(200, {"ok": True, "activeProfileId": "prof-1", "name": "日常配置"})
            if path == "/api/v1/copilot/inspect":
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "code": body.get("code") or "",
                        "stageName": "12-17",
                        "title": "挂机作业",
                        "type": "Copilot",
                        "operatorCount": 1,
                        "operators": [{"name": "棘刺", "skill": 3, "elite": 2, "level": 90}],
                        "groups": [],
                    },
                )
            if path == "/api/v1/copilot/run":
                return self._send_json(200, {"ok": True, "started": True, "stageName": "12-17", "title": "挂机作业", "tasks": ["Copilot"]})
            if path == "/api/v1/schedules/sch-1/enabled":
                state.schedules[0]["enabled"] = bool(body.get("enabled"))
                return self._send_json(200, {"ok": True, "id": "sch-1", "enabled": state.schedules[0]["enabled"]})
            if path == "/api/v1/resource/check":
                return self._send_json(200, {"ok": True, "available": False, "currentVersion": "2026-12-20"})
            if path == "/api/v1/resource/update":
                return self._send_json(200, {"ok": True, "source": "GITHUB", "currentVersion": "2026-12-20"})
            if path == "/api/v1/resource/hot-update":
                return self._send_json(200, {"ok": True, "completed": True, "revision": 2, "coreRevision": 1, "stageActivity": {"Official": {}}})
            if path == "/api/v1/overrides/tasks":
                tasks_obj = body.get("tasks") or {}
                return self._send_json(200, {"ok": True, "enabled": True, "keyCount": len(tasks_obj), "keys": list(tasks_obj.keys()), "invalidated": True})
            if path == "/api/v1/input":
                nx = int(round(float(body.get("x", 0)) * (1.28 if body.get("normalized") else 1.0)))
                ny = int(round(float(body.get("y", 0)) * (0.72 if body.get("normalized") else 1.0)))
                return self._send_json(200, {"ok": True, "backend": "remote_service_native", "action": body.get("action", "tap"), "displayId": 2, "x": nx, "y": ny})
            if path in ("/api/v1/game/launch", "/api/v1/game/close"):
                return self._send_json(200, {"ok": True, "clientType": body.get("clientType") or "Bilibili"})

            self._send_json(404, {"ok": False, "code": "not_found", "error": path})

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth(path, qs):
                return
            body = self._read_body()
            state.last_requests.append(("PATCH", path, body))
            if path == "/api/v1/settings":
                if "runMode" in body:
                    state.run_mode = body["runMode"]
                if "muteOnGameLaunch" in body:
                    state.mute = bool(body["muteOnGameLaunch"])
                return self._send_json(200, {"ok": True, "runMode": state.run_mode, "muteOnGameLaunch": state.mute})
            if path.startswith("/api/v1/profiles/"):
                return self._send_json(200, {"ok": True, "profile": {"id": "prof-1", "name": body.get("name", "日常配置")}})
            self._send_json(404, {"ok": False, "code": "not_found", "error": path})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth(path, qs):
                return
            state.last_requests.append(("DELETE", path, None))
            if path.startswith("/api/v1/profiles/"):
                return self._send_json(200, {"ok": True, "deletedId": "prof-2", "activeProfileId": "prof-1"})
            self._send_json(404, {"ok": False, "code": "not_found", "error": path})

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


class CliEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server, cls.thread, cls.state = start_mock_server()
        cls.port = cls.server.server_port
        cls.base_args = ["--transport", "local", "--host", "127.0.0.1", "--port", str(cls.port), "--token", MOCK_TOKEN]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(self.base_args + argv)
        return rc, out.getvalue(), err.getvalue()

    def test_auth_rejected_on_bad_token(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(["--host", "127.0.0.1", "--port", str(self.port), "--token", "wrong", "status"])
        self.assertEqual(rc, 1)
        self.assertIn("401", err.getvalue())

    def test_doctor_status_caps(self) -> None:
        rc, out, _ = self._run_cli(["doctor"])
        self.assertEqual(rc, 0)
        self.assertIn("0.30.2", out)
        self.assertIn("SHIZUKU", out)

        rc, out, _ = self._run_cli(["status"])
        self.assertEqual(rc, 0)
        self.assertIn("日常配置", out)

        rc, out, _ = self._run_cli(["caps", "Fight"])
        self.assertEqual(rc, 0)
        self.assertIn("stage1", out)

        rc, out, _ = self._run_cli(["caps", "Custom"])
        self.assertEqual(rc, 0)
        self.assertIn("原生 MaaTaskType", out)

        rc, out, _ = self._run_cli(["copilot", "search", "12-17", "--raid", "--limit", "10"])
        self.assertEqual(rc, 0)
        self.assertIn("prts://12345", out)

        rc, out, _ = self._run_cli(["--json", "caps"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["taskTypes"][0]["type"], "Fight")

    def test_run_daily_with_sse_wait_and_raw(self) -> None:
        rc, out, _ = self._run_cli(["run", "daily", "--stage", "1-7", "--times", "3", "--medicine", "1", "--wait"])
        self.assertEqual(rc, 0)
        self.assertIn("开始作战 1-7", out)
        self.assertIn("finalState=IDLE", out)

        # 检查发送给服务端的任务链结构
        post_runs = [b for m, p, b in self.state.last_requests if m == "POST" and p == "/api/v1/run"]
        last_body = post_runs[-1]
        fight_nodes = [t for t in last_body["tasks"] if t["type"] == "Fight"]
        self.assertEqual(fight_nodes[0]["params"]["stage1"], "1-7")
        self.assertEqual(fight_nodes[0]["params"]["maxTimes"], 3)
        self.assertEqual(fight_nodes[0]["params"]["medicineNumber"], 1)

        rc, out, _ = self._run_cli(["--json", "raw", "Recruit", '{"confirm":[-1],"times":0}'])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_copilot_inspect_and_run_local_file(self) -> None:
        rc, out, _ = self._run_cli(["copilot", "search", "挂机", "--level", "12-17"])
        self.assertEqual(rc, 0)
        self.assertIn("prts://12345", out)

        rc, out, _ = self._run_cli(["copilot", "inspect", "prts://12345"])
        self.assertEqual(rc, 0)
        self.assertIn("棘刺", out)

        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "stage.json"
            fp.write_text('{"stage_name":"12-17","opers":[],"actions":[]}', encoding="utf-8")
            rc, out, _ = self._run_cli(["--json", "copilot", "run", str(fp), "--times", "2", "--no-formation"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])

    def test_data_export_and_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shot = Path(tmp) / "game.jpg"
            rc, out, _ = self._run_cli(["screenshot", "-o", str(shot)])
            self.assertEqual(rc, 0)
            self.assertEqual(shot.read_bytes(), FAKE_JPEG)

            ob_export = Path(tmp) / "operbox.json"
            rc, out, _ = self._run_cli(["data", "operbox", "--rarity", "6", "--export", str(ob_export)])
            self.assertEqual(rc, 0)
            self.assertIn("伊内丝", out)
            self.assertNotIn("阿米娅", out)
            self.assertTrue(ob_export.is_file())

            rc, out, _ = self._run_cli(["data", "depot", "--top", "5"])
            self.assertEqual(rc, 0)
            self.assertIn("30012", out)

    def test_profiles_schedules_resource_settings_stop_config(self) -> None:
        for cmd in (
            ["profile", "list"],
            ["profile", "create", "肉鸽配置"],
            ["profile", "switch", "prof-1"],
            ["profile", "rename", "prof-1", "日常配置"],
            ["profile", "delete", "prof-2"],
            ["schedule", "list"],
            ["schedule", "disable", "sch-1"],
            ["schedule", "enable", "sch-1"],
            ["resource", "status"],
            ["resource", "check"],
            ["resource", "update", "--source", "GITHUB"],
            ["game", "launch", "Bilibili"],
            ["game", "close", "Bilibili"],
            ["settings", "set", "--run-mode", "BACKGROUND", "--mute-on-game-launch"],
            ["stop", "--close-game"],
        ):
            rc, _, err = self._run_cli(cmd)
            self.assertEqual(rc, 0, f"cmd failed: {cmd} stderr={err}")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "cfg.json"
            rc, out, _ = self._run_cli(
                ["--config-file", str(cfg_file), "config", "set", "--name", "phone", "--transport", "adb", "--make-default"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_file.is_file())
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["default_target"], "phone")
            self.assertEqual(saved["targets"]["phone"]["transport"], "adb")

    def test_adb_transport_auto_token_and_cleanup(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> mock.Mock:
            calls.append(cmd)
            res = mock.Mock()
            if "cat" in cmd:
                res.returncode = 0
                res.stdout = json.dumps({"port": self.port, "token": MOCK_TOKEN})
                res.stderr = ""
            else:
                res.returncode = 0
                res.stdout = ""
                res.stderr = ""
            return res

        target = TargetConfig(transport="adb", adb_serial="emulator-5554", auto_wake=False)
        with mock.patch("maameow_cli.transport.subprocess.run", side_effect=fake_run):
            with MeowTransport(target) as tr:
                self.assertEqual(tr.token, MOCK_TOKEN)
                self.assertIsNotNone(tr._adb_forwarded_local_port)
        # 退出后必须调用 adb forward --remove
        self.assertTrue(any("forward" in c and "--remove" in c for c in calls))

        # 验证 ApiError 类型导出正确
        self.assertTrue(issubclass(ApiError, RuntimeError))


if __name__ == "__main__":
    unittest.main()
