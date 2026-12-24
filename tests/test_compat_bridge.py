"""端到端测试 compat_bridge.py 对旧版 maa_bridge.py (maa-astrbot) 协议的兼容性。"""
from __future__ import annotations

import http.client
import json
import threading
import unittest

from maameow_cli.compat_bridge import make_compat_server
from maameow_cli.config import TargetConfig
from tests.test_cli_client_and_commands import FAKE_JPEG, MOCK_TOKEN, start_mock_server


class CompatBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.upstream, cls.upstream_thread, cls.state = start_mock_server()
        target = TargetConfig(
            transport="local",
            host="127.0.0.1",
            port=cls.upstream.server_port,
            token=MOCK_TOKEN,
        )
        cls.compat = make_compat_server(target, listen_host="127.0.0.1", listen_port=0)
        cls.compat_thread = threading.Thread(target=cls.compat.serve_forever, daemon=True)
        cls.compat_thread.start()
        cls.compat_port = cls.compat.server_port

    @classmethod
    def tearDownClass(cls) -> None:
        cls.compat.shutdown()
        cls.compat.server_close()
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.compat_port, timeout=10)
        headers = {}
        raw = b""
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        conn.close()
        return status, data

    def test_legacy_maa_astrbot_endpoints(self) -> None:
        code, raw = self._req("GET", "/ping")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        code, raw = self._req("GET", "/status")
        self.assertEqual(code, 200)
        st = json.loads(raw)
        self.assertTrue(st["ok"])
        self.assertTrue(st["app_running"])
        self.assertIn("task_running", st)

        code, raw = self._req("GET", "/capabilities")
        self.assertEqual(code, 200)
        caps = json.loads(raw)
        self.assertEqual(caps["task_types"][0]["type"], "Fight")

        code, raw = self._req("GET", "/profiles")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["profiles"][0]["name"], "日常配置")

        code, raw = self._req("GET", "/result?what=OperBoxInfo")
        self.assertEqual(code, 200)
        res_ob = json.loads(raw)
        self.assertTrue(res_ob["ok"])
        self.assertEqual(len(res_ob["data"]["details"]["own_opers"]), 2)

        code, raw = self._req("GET", "/result?what=DepotInfo")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["data"]["details"]["items"]["30012"], 180)

        code, raw = self._req("GET", "/screenshot")
        self.assertEqual(code, 200)
        self.assertEqual(raw, FAKE_JPEG)

        code, raw = self._req("POST", "/run", {"tasks": [{"type": "Fight", "params": {"stage1": "1-7"}}], "client": "Bilibili"})
        self.assertEqual(code, 200)
        run_res = json.loads(raw)
        self.assertTrue(run_res["ok"])
        self.assertTrue(run_res["skip_countdown"]["skipped"])

        code, raw = self._req("POST", "/copilot", {"code": "prts://12345"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        code, raw = self._req("POST", "/raw", {"type": "Recruit", "params": {"confirm": [-1]}})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        code, raw = self._req("POST", "/stop", {})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        # 验证 /api/v1/* 透明代理转发（供同机 AstrBot 直接调新版全量能力）
        code, raw = self._req("GET", "/api/v1/doctor")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["appVersion"], "0.30.2")

        code, raw = self._req("GET", "/api/v1/screenshot")
        self.assertEqual(code, 200)
        self.assertEqual(raw, FAKE_JPEG)

        code, raw = self._req("POST", "/api/v1/copilot/inspect", {"code": "prts://12345"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["stageName"], "12-17")

        # 验证新增扩展端点：asst_diag 与 copilot/fetch_and_save
        code, raw = self._req("GET", "/api/v1/ext/asst_diag?lines=50")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

        code, raw = self._req(
            "POST",
            "/api/v1/ext/copilot/fetch_and_save",
            {"json": '{"stage_name":"act47side_ex08","opers":[],"actions":[]}', "fileName": "test_ex8.json"},
        )
        self.assertEqual(code, 200)
        saved = json.loads(raw)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["data"]["stage_name"], "act47side_ex08")

        # 验证 /api/v1/ext/copilot/auto 自动拼装 StartUp + 原生导航模板 Custom + copilot_list
        code, raw = self._req(
            "POST",
            "/api/v1/ext/copilot/auto",
            {
                "savedPath": saved["savedPath"],
                "raid": True,
                "times": 2,
                "support": True,
                "clientType": "Bilibili",
                "navActivity": "未许之地",
                "navZone": "逃离哥伦比亚,EX",
                "stageCode": "UR-EX-8",
            },
        )
        self.assertEqual(code, 200)
        auto_res = json.loads(raw)
        self.assertTrue(auto_res["ok"])
        self.assertTrue(auto_res["raid"])
        self.assertEqual(auto_res["times"], 2)
        self.assertEqual(auto_res["navTasks"], ["CliNav@Begin"])
        last_ovr_req = [b for m, p, b in self.state.last_requests if m == "POST" and p == "/api/v1/overrides/tasks"][-1]
        self.assertTrue(last_ovr_req["enabled"])
        self.assertIn("CliNav@Begin", last_ovr_req["tasks"])
        self.assertIn("CliNav@GoTerminal", last_ovr_req["tasks"])
        self.assertIn("CliNav@TerminalActivity", last_ovr_req["tasks"])
        self.assertIn("CliNav@EnterZone", last_ovr_req["tasks"])
        self.assertIn("CliNav@StageReady", last_ovr_req["tasks"])
        self.assertIn("#self", last_ovr_req["tasks"]["CliNav@GoTerminal"]["next"])
        self.assertIn("#self", last_ovr_req["tasks"]["CliNav@TerminalActivity"]["next"])
        self.assertIn("#self", last_ovr_req["tasks"]["CliNav@EnterZone"]["next"])
        self.assertIn("UR-EX-", last_ovr_req["tasks"]["CliNav@StageReady"]["text"])
        self.assertLessEqual(
            last_ovr_req["tasks"]["CliNav@StageReady"]["roi"][1] + last_ovr_req["tasks"]["CliNav@StageReady"]["roi"][3],
            520,
        )
        last_raw_req = [b for m, p, b in self.state.last_requests if m == "POST" and p == "/api/v1/raw"][-1]
        self.assertEqual(last_raw_req["tasks"][0]["type"], "StartUp")
        self.assertEqual(last_raw_req["tasks"][1]["type"], "Custom")
        self.assertEqual(last_raw_req["tasks"][1]["params"]["task_names"], ["CliNav@Begin"])
        self.assertEqual(last_raw_req["tasks"][2]["type"], "Copilot")
        self.assertEqual(len(last_raw_req["tasks"][2]["params"]["copilot_list"]), 2)
        self.assertTrue(last_raw_req["tasks"][2]["params"]["copilot_list"][0]["is_raid"])
        self.assertEqual(last_raw_req["tasks"][2]["params"]["support_unit_usage"], 1)

        from maameow_cli.compat_bridge import parse_asst_diagnostics

        diag = parse_asst_diagnostics(
            'TaskChainStart {"taskchain":"Custom"}\n'
            'SubTaskExtraInfo {"details":{"task":"CliNav@GoTerminal"},"what":"ExceededLimit"}\n'
            'TaskChainCompleted {"taskchain":"Custom"}\n'
            'TaskChainStart {"taskchain":"Copilot"}\n'
            '[ERR] set_specific_support_unit | Current support unit usage is not SupportUnitUsage::Specific\n'
            '[ERR] Unknown task: FightSeries-OldMethodFlag\n'
            '[ERR] Task FightSeries-OldMethodFlag not found\n'
            'No stage template available, using image-based OCR for UR-EX-8\n'
            'SubTaskStart {"details":{"task":"StageNavigationSlowlySwipeLeft"}}\n'
            'SubTaskStart {"details":{"task":"StageNavigationSlowlySwipeLeft"}}\n'
            'SubTaskStart {"details":{"task":"StageNavigationSlowlySwipeLeft"}}\n'
            '{"cur_retry":3,"to_be_recognized":["BattleStartNormal","BattleStartRaid"]}\n'
            'SubTaskExtraInfo {"details":{"operators":["斩业星熊","炎熔"]},"what":"OperatorMissing"}\n'
            'SubTaskError {"first":["BattleStartAll"]}\n'
            'TaskChainError {"taskchain":"Copilot"}\n'
        )
        self.assertTrue(diag["hasTaskChainError"])
        self.assertEqual(diag["taskchain"], "Copilot")
        self.assertEqual(diag["stageSwipeCount"], 3)
        self.assertIn("UR-EX-8", diag["noStageTemplate"])
        self.assertTrue(any("BattleStartNormal" in x for x in diag["failedRecognitions"]))
        self.assertEqual(diag["errors"], [])
        self.assertIn("CliNav@GoTerminal", diag["exceededLimits"])
        self.assertEqual(diag["missingOperators"], ["斩业星熊", "炎熔"])
        self.assertFalse(diag["navReachedStage"])

        # 验证 /api/v1/ext/input 走原生 /api/v1/input（RemoteService 息屏通道）
        code, raw = self._req(
            "POST",
            "/api/v1/ext/input",
            {"action": "tap", "displayId": 3, "x": 500, "y": 500, "normalized": True},
        )
        self.assertEqual(code, 200)
        inp = json.loads(raw)
        self.assertTrue(inp["ok"])
        self.assertEqual(inp["backend"], "remote_service_native")
        self.assertEqual(inp["x"], 640)
        self.assertEqual(inp["y"], 360)


if __name__ == "__main__":
    unittest.main()
