"""测试 apply_overlay.py 与 check_compat.py 的幂等性、回滚与符号检测。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import apply_overlay  # noqa: E402
import check_compat  # noqa: E402


SAMPLE_MAA_APPLICATION = """package com.aliothmoon.maameow

class MaaApplication : Application() {
    private fun postCreateApplication() {
        cleanCachedUpdateApks()
        doSyncScheduleAlarms()
    }
}
"""


class OverlayScriptsTest(unittest.TestCase):
    def test_apply_idempotent_and_revert_exact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp)
            app_kt = upstream / "app/src/main/java/com/aliothmoon/maameow/MaaApplication.kt"
            app_kt.parent.mkdir(parents=True, exist_ok=True)
            app_kt.write_text(SAMPLE_MAA_APPLICATION, encoding="utf-8")

            manifest = apply_overlay.load_manifest()

            # 干跑不写入
            apply_overlay.copy_overlay_dirs(upstream, manifest, dry_run=True)
            res_dry = apply_overlay.apply_injections(upstream, manifest, dry_run=True)
            self.assertEqual(res_dry[0]["status"], "injected")
            self.assertEqual(app_kt.read_text(encoding="utf-8"), SAMPLE_MAA_APPLICATION)
            self.assertFalse((upstream / "app/src/main/java/com/aliothmoon/maameow/cli").exists())

            # 首次合入
            copied = apply_overlay.copy_overlay_dirs(upstream, manifest, dry_run=False)
            self.assertGreaterEqual(len(copied), 6)
            res1 = apply_overlay.apply_injections(upstream, manifest, dry_run=False)
            self.assertEqual(res1[0]["status"], "injected")
            injected_text = app_kt.read_text(encoding="utf-8")
            self.assertIn("CliServerBootstrap.start(this)", injected_text)
            self.assertTrue((upstream / "app/src/main/java/com/aliothmoon/maameow/cli/MeowAdapter.kt").is_file())

            # 二次合入必须幂等
            res2 = apply_overlay.apply_injections(upstream, manifest, dry_run=False)
            self.assertEqual(res2[0]["status"], "already_applied")
            self.assertEqual(app_kt.read_text(encoding="utf-8"), injected_text)

            # 还原必须字节级一致且清空 cli 目录
            rev = apply_overlay.revert_overlay(upstream, manifest, dry_run=False)
            self.assertEqual(rev["injections"][0]["status"], "reverted")
            self.assertEqual(app_kt.read_text(encoding="utf-8"), SAMPLE_MAA_APPLICATION)
            self.assertFalse((upstream / "app/src/main/java/com/aliothmoon/maameow/cli").exists())

    def test_missing_anchor_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp)
            app_kt = upstream / "app/src/main/java/com/aliothmoon/maameow/MaaApplication.kt"
            app_kt.parent.mkdir(parents=True, exist_ok=True)
            app_kt.write_text("package com.aliothmoon.maameow\nclass MaaApplication\n", encoding="utf-8")

            manifest = apply_overlay.load_manifest()
            with self.assertRaises(RuntimeError) as ctx:
                apply_overlay.apply_injections(upstream, manifest, dry_run=False)
            self.assertIn("锚点未找到", str(ctx.exception))

    def test_check_compat_detects_missing_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp)
            app_kt = upstream / "app/src/main/java/com/aliothmoon/maameow/MaaApplication.kt"
            app_kt.parent.mkdir(parents=True, exist_ok=True)
            app_kt.write_text(SAMPLE_MAA_APPLICATION, encoding="utf-8")

            report = check_compat.run_compat_check(upstream)
            self.assertFalse(report["ok"])
            self.assertEqual(report["passed"], 1)
            self.assertGreater(len(report["failures"]), 10)
            self.assertEqual(report["anchor_failures"], [])

    def test_cli_json_output_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp)
            app_kt = upstream / "app/src/main/java/com/aliothmoon/maameow/MaaApplication.kt"
            app_kt.parent.mkdir(parents=True, exist_ok=True)
            app_kt.write_text(SAMPLE_MAA_APPLICATION, encoding="utf-8")
            rc = apply_overlay.main(["--upstream", str(upstream), "--check", "--json"])
            self.assertEqual(rc, 0)
            # 确保 manifest 本身是合法 JSON
            data = json.loads((ROOT / "overlay/manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(data["protocol_version"], "v1")


if __name__ == "__main__":
    unittest.main()
