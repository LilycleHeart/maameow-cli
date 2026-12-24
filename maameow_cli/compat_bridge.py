"""兼容旧版 maa_bridge.py (maa-astrbot) 的本地 HTTP 适配层。

让现有的 astrbot_plugin_maa_llm (默认连接 http://127.0.0.1:39001)
0 行代码修改即可切换到新版 App 内置 CLI API：
  - 免 Root 读写 DataStore
  - 免 am force-stop 重启 App
  - 免 30 秒倒计时 & uiautomator 点按钮
  - 新增支持 /copilot、/raw、/screenshot 增强接口
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from maameow_cli.client import MeowClient
from maameow_cli.config import TargetConfig
from maameow_cli.transport import ApiError, TransportError

PRTS_COPILOT_GET_URL = "https://prts.maa.plus/copilot/get/{cid}"


def parse_prts_id(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"(?:prts://|maa://)?(\d+)", s, re.IGNORECASE)
    return int(m.group(1)) if m else None


def fetch_prts_copilot(code: str, timeout: float = 20.0) -> tuple[int, dict[str, Any], str]:
    cid = parse_prts_id(code)
    if cid is None:
        raise ValueError(f"无法解析作业神秘代码: {code}")
    req = urllib.request.Request(
        PRTS_COPILOT_GET_URL.format(cid=cid),
        headers={"User-Agent": "maameow-cli/0.1", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if payload.get("status_code") != 200 or not payload.get("data"):
        raise ValueError(f"PRTS 作业站返回失败: status={payload.get('status_code')} msg={payload.get('message')}")
    content = str(payload["data"].get("content") or "").strip()
    if not content:
        raise ValueError(f"作业 prts://{cid} 内容为空")
    parsed = json.loads(content)
    return cid, parsed, content


def save_copilot_file_for_app(package_name: str, file_name: str, content: str) -> str:
    """将作业 JSON 原子落盘到 MAA-Meow 外置 copilot 目录并保持 App 属主可读。"""
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", file_name)
    if not safe_name.endswith(".json"):
        safe_name += ".json"
    copilot_dir = f"/storage/emulated/0/Android/data/{package_name}/files/Maa/copilot"
    target_path = f"{copilot_dir}/{safe_name}"

    if not os.path.isdir("/data/data/com.termux"):
        # 非手机环境（如单测或 PC）：落到本地临时目录
        import tempfile

        local_dir = os.path.join(tempfile.gettempdir(), "maameow-copilot")
        os.makedirs(local_dir, exist_ok=True)
        local_path = os.path.join(local_dir, safe_name)
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(content)
        return local_path

    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    shell_cmd = (
        f"mkdir -p '{copilot_dir}' && "
        f"OWNER=$(stat -c '%u:%g' '{copilot_dir}' 2>/dev/null || echo '') && "
        f"base64 -d > '{target_path}.tmp' && "
        f"mv -f '{target_path}.tmp' '{target_path}' && "
        f"chmod 660 '{target_path}' && "
        f"if [ -n \"$OWNER\" ]; then chown \"$OWNER\" '{target_path}' 2>/dev/null || true; fi"
    )
    proc = subprocess.run(
        ["su", "-c", shell_cmd],
        input=b64.encode("ascii"),
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"写入作业文件失败: {err or proc.returncode}")
    return target_path


def read_asst_diagnostics(package_name: str, lines: int = 800) -> dict[str, Any]:
    """从 MAA-Meow 的 asst.log 提取最近一次任务链的结构化诊断摘要。"""
    log_path = f"/sdcard/Android/data/{package_name}/files/Maa/debug/asst.log"
    text = ""
    if os.path.isdir("/data/data/com.termux"):
        n = max(100, min(int(lines or 800), 3000))
        proc = subprocess.run(
            ["su", "-c", f"tail -n {n} '{log_path}' 2>/dev/null"],
            capture_output=True,
            timeout=15,
        )
        if proc.returncode == 0:
            text = proc.stdout.decode("utf-8", "replace")
    return parse_asst_diagnostics(text)


def parse_asst_diagnostics(text: str) -> dict[str, Any]:
    """解析 asst.log 尾部文本，提取最近一次 TaskChainStart 之后的失败原因、导航超限与缺干员线索。"""
    all_lines = text.splitlines()
    # 截取最近一次 TaskChainStart 之后的日志，同时向前多看最近一段（捕获前置 Custom 导航超限）
    chain_starts = [idx for idx, ln in enumerate(all_lines) if "TaskChainStart" in ln]
    start_idx = chain_starts[-1] if chain_starts else 0
    window_start_idx = chain_starts[-2] if len(chain_starts) >= 2 else start_idx
    recent = all_lines[start_idx:]
    window = all_lines[window_start_idx:]

    taskchain = ""
    has_taskchain_error = False
    has_taskchain_completed = False
    no_stage_template = ""
    stage_swipe_count = 0
    last_subtask = ""
    subtask_errors: list[str] = []
    failed_recognitions: list[str] = []
    exceeded_limits: list[str] = []
    missing_operators: list[str] = []
    nav_reached_stage = False
    err_lines: list[str] = []
    wrn_lines: list[str] = []
    summary_lines: list[str] = []

    # 扫描近两段任务链里的导航超限与 StageReady 命中状态（避免 StartUp->Custom->Copilot 时丢失 Custom 导航失败线索）
    for ln in window:
        if '"what":"ExceededLimit"' in ln or "ExceededLimit" in ln:
            m_task = re.search(r'"task":"([^"]+)"', ln)
            tag = m_task.group(1) if m_task else ln[-120:]
            if tag not in exceeded_limits:
                exceeded_limits.append(tag)
        if "CliNav@StageReady" in ln and ("SubTaskStart" in ln or "SubTaskCompleted" in ln):
            nav_reached_stage = True

    for ln in recent:
        if "TaskChainStart" in ln:
            m = re.search(r'"taskchain":"([^"]+)"', ln)
            if m:
                taskchain = m.group(1)
            summary_lines.append(ln[-180:])
        elif "TaskChainError" in ln:
            has_taskchain_error = True
            summary_lines.append(ln[-180:])
        elif "TaskChainCompleted" in ln or "AllTasksCompleted" in ln:
            has_taskchain_completed = True
            summary_lines.append(ln[-180:])
        elif "No stage template available" in ln:
            no_stage_template = ln.split("]", 4)[-1].strip()[-140:]
            summary_lines.append(no_stage_template)
        elif "StageNavigationSlowlySwipe" in ln and "SubTaskStart" in ln:
            stage_swipe_count += 1
            last_subtask = "StageNavigationSlowlySwipe"
        elif "SubTaskStart" in ln:
            m = re.search(r'"task":"([^"]+)"', ln)
            if m:
                last_subtask = m.group(1)
        elif "SubTaskError" in ln:
            m = re.search(r'"first":\[([^\]]+)\]', ln)
            tag = m.group(1) if m else ln[-120:]
            subtask_errors.append(tag)
            summary_lines.append(ln[-180:])
        elif "OperatorMissing" in ln:
            m_ops = re.search(r'"operators":\[([^\]]+)\]', ln)
            if m_ops:
                for raw_op in m_ops.group(1).split(","):
                    op_name = raw_op.strip().strip('"').strip("'")
                    if op_name and op_name not in missing_operators:
                        missing_operators.append(op_name)
            summary_lines.append(ln[-180:])
        elif "to_be_recognized" in ln and '"cur_retry":3' in ln:
            m = re.search(r'"to_be_recognized":\[([^\]]+)\]', ln)
            if m:
                failed_recognitions.append(m.group(1))
        if "[ERR]" in ln:
            # 过滤 MaaCore 已知无害日志，避免把实际成功的任务误判为失败：
            # 1) support_unit_usage != Specific(2) 时初始化必打
            # 2) 新版连战流程探测旧版标记任务 FightSeries-OldMethodFlag
            if "set_specific_support_unit" in ln and "SupportUnitUsage::Specific" in ln:
                continue
            if "FightSeries-OldMethodFlag" in ln:
                continue
            err_lines.append(ln[-220:])
        elif "[WRN]" in ln and "filenum_ctrl" not in ln:
            wrn_lines.append(ln[-200:])

    return {
        "ok": True,
        "taskchain": taskchain,
        "hasTaskChainError": has_taskchain_error,
        "hasTaskChainCompleted": has_taskchain_completed,
        "noStageTemplate": no_stage_template,
        "stageSwipeCount": stage_swipe_count,
        "lastSubtask": last_subtask,
        "navReachedStage": nav_reached_stage,
        "exceededLimits": exceeded_limits[-10:],
        "missingOperators": missing_operators[-12:],
        "subtaskErrors": subtask_errors[-10:],
        "failedRecognitions": failed_recognitions[-10:],
        "errors": err_lines[-10:],
        "warnings": wrn_lines[-10:],
        "summaryLines": summary_lines[-15:],
    }


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """从 JPEG 二进制头快速解析 (width, height)，解析失败返回默认虚拟屏 (1280, 720)。"""
    i = 2
    n = len(data)
    while i + 9 < n and data[i] == 0xFF:
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h = int.from_bytes(data[i + 5 : i + 7], "big")
            w = int.from_bytes(data[i + 7 : i + 9], "big")
            if w > 0 and h > 0:
                return w, h
            break
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            break
        i += 2 + length
    return 1280, 720


def build_activity_nav_template(
    *,
    activity_names: list[str],
    zone_names: list[str] | None = None,
    stage_code: str = "",
    prefix: str = "CliNav",
) -> tuple[dict[str, Any], list[str]]:
    """生成经过真机验证的标准 MaaCore 活动/EX 导航模板 JSON，写入 overrides 后由 Custom 原生执行。

    路径设计（兼顾准确率与速度，避免全屏 OCR 耗时和终端页「前往上一次作战」误判）：
      1. 若已在终端页 -> 识别左下角白底黑字活动入口（如 <未许之地>活动已开放，ROI [40,460,480,200]）；
      2. 若在主界面 -> 识别「终端」(ROI [820,90,260,140]，OCR 置信度 >0.99) 进入终端页；
      3. 若已在选关地图页 -> 识别地图区 [40,80,1200,440]（避开终端右下角 y=530..630 的上次作战）直接 Stop；
      4. 若在活动主界面 -> 识别右侧子分区区 [560,180,720,460]（避开选关页底部 y=660..710 的 tab）点进分区。
    """
    act_texts = [t.strip() for t in activity_names if t and t.strip()]
    if not act_texts:
        raise ValueError("activity_names 不能为空")
    zone_texts = [t.strip() for t in (zone_names or []) if t and t.strip()]
    stage_text = (stage_code or "").strip().upper()

    stage_match_texts: list[str] = []
    if stage_text:
        stage_match_texts.append(stage_text)
        # 若关卡形如 UR-EX-8 / DS-S-1 / ACT-EX-3，加上同区前缀 UR-EX-，进到目标选关页即立刻交给 Copilot 滑屏找关
        m_prefix = re.match(r"^([A-Z0-9]+-(?:EX|S|MO|TR)-)\d+$", stage_text)
        if m_prefix:
            pref = m_prefix.group(1)
            if pref not in stage_match_texts:
                stage_match_texts.append(pref)

    entry_key = f"{prefix}@Begin"
    go_terminal_key = f"{prefix}@GoTerminal"
    term_activity_key = f"{prefix}@TerminalActivity"
    home_banner_key = f"{prefix}@HomeBanner"
    enter_zone_key = f"{prefix}@EnterZone"
    stage_ready_key = f"{prefix}@StageReady"

    tasks: dict[str, Any] = {}
    after_activity = [stage_ready_key, enter_zone_key] if zone_texts else ([stage_ready_key, "Stop"] if stage_match_texts else ["Stop"])

    # 顺序极其关键：先查终端页活动入口 & 主界面「终端」，避免终端页右下角「前往上一次作战」误触发 StageReady
    begin_next: list[str] = [term_activity_key, go_terminal_key]
    if stage_match_texts:
        begin_next.append(stage_ready_key)
    if zone_texts:
        begin_next.append(enter_zone_key)
    begin_next.append(home_banner_key)

    tasks[entry_key] = {
        "doc": "CLI 自动生成的原生导航入口（主界面->终端->活动->子分区->选关页）",
        "algorithm": "JustReturn",
        "next": begin_next,
    }
    tasks[go_terminal_key] = {
        "doc": "主界面点击「终端」进入终端页（实测 OCR 命中率 >99.9%，远稳于花哨艺术字横幅）",
        "algorithm": "OcrDetect",
        "action": "ClickSelf",
        "text": ["终端"],
        "roi": [820, 90, 260, 140],
        "postDelay": 2500,
        "maxTimes": 6,
        "next": ([term_activity_key, enter_zone_key, "#self"] if zone_texts else [term_activity_key, "#self"]),
    }
    tasks[term_activity_key] = {
        "doc": "终端页左下角白底黑字活动入口 OCR 识别点击（如 <未许之地>活动已开放）",
        "algorithm": "OcrDetect",
        "action": "ClickSelf",
        "text": act_texts,
        "roi": [40, 460, 480, 200],
        "postDelay": 3500,
        "maxTimes": 6,
        "next": after_activity + ["#self"],
    }
    tasks[home_banner_key] = {
        "doc": "兜底：主界面右上角活动横幅 OCR 识别点击",
        "algorithm": "OcrDetect",
        "action": "ClickSelf",
        "text": act_texts,
        "roi": [980, 80, 300, 200],
        "postDelay": 3500,
        "maxTimes": 3,
        "next": after_activity + ["#self"],
    }
    if zone_texts:
        tasks[enter_zone_key] = {
            "doc": "活动主界面右侧子分区/EX 关入口 OCR 识别点击（避开选关页底部 tab）",
            "algorithm": "OcrDetect",
            "action": "ClickSelf",
            "text": zone_texts,
            "roi": [560, 180, 720, 460],
            "postDelay": 2500,
            "maxTimes": 6,
            "next": ([stage_ready_key, "#self", "Stop"] if stage_match_texts else ["#self", "Stop"]),
        }
    if stage_match_texts:
        tasks[stage_ready_key] = {
            "doc": "地图区出现目标关卡或同区前缀即停止导航，把选关与作战交给 Copilot（避开终端右下角上次作战）",
            "algorithm": "OcrDetect",
            "action": "Stop",
            "text": stage_match_texts,
            "roi": [40, 80, 1200, 440],
        }
    return tasks, [entry_key]


def dispatch_virtual_display_input(
    display_id: int,
    *,
    action: str,
    x: float | None = None,
    y: float | None = None,
    x2: float | None = None,
    y2: float | None = None,
    duration_ms: int = 300,
    key: str | int | None = None,
    normalized: bool = False,
    screen_w: int = 1280,
    screen_h: int = 720,
) -> dict[str, Any]:
    """兼容旧版 APK 的坐标校验与命令构造（新版 APK 优先走 App 原生 POST /api/v1/input 息屏通道）。"""
    if display_id <= 0:
        raise ValueError("后台虚拟屏未就绪（backgroundDisplayId <= 0），请先启动游戏或唤醒 MAA")
    act = (action or "").strip().lower()
    if act not in ("tap", "swipe", "key", "keyevent"):
        raise ValueError(f"不支持的 input action: {action}（支持 tap / swipe / key）")

    def _coord(val: float | None, limit: int, name: str) -> int:
        if val is None:
            raise ValueError(f"缺少坐标参数 {name}")
        v = float(val)
        if normalized:
            v = v / 1000.0 * limit
        return max(0, min(limit - 1, int(round(v))))

    if act == "tap":
        px, py = _coord(x, screen_w, "x"), _coord(y, screen_h, "y")
        cmd_str = f"input touchscreen -d {int(display_id)} tap {px} {py}"
        detail: dict[str, Any] = {"action": "tap", "displayId": display_id, "x": px, "y": py}
    elif act == "swipe":
        px1, py1 = _coord(x, screen_w, "x"), _coord(y, screen_h, "y")
        px2, py2 = _coord(x2, screen_w, "x2"), _coord(y2, screen_h, "y2")
        dur = max(50, min(int(duration_ms or 300), 3000))
        cmd_str = f"input touchscreen -d {int(display_id)} swipe {px1} {py1} {px2} {py2} {dur}"
        detail = {
            "action": "swipe",
            "displayId": display_id,
            "x": px1,
            "y": py1,
            "x2": px2,
            "y2": py2,
            "durationMs": dur,
        }
    else:
        raw_key = str(key or "").strip().upper()
        if not raw_key:
            raise ValueError("缺少 key 参数（如 BACK / KEYCODE_BACK / 4）")
        if raw_key == "BACK":
            raw_key = "KEYCODE_BACK"
        elif raw_key == "HOME":
            raw_key = "KEYCODE_HOME"
        elif not re.match(r"^(?:KEYCODE_[A-Z0-9_]+|\d+)$", raw_key):
            raise ValueError(f"非法 keyevent 参数: {raw_key}")
        cmd_str = f"input -d {int(display_id)} keyevent {raw_key}"
        detail = {"action": "key", "displayId": display_id, "key": raw_key}

    return {"ok": True, "dryRun": True, "command": cmd_str, "screen": [screen_w, screen_h], **detail}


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
                if path == "/api/v1/ext/asst_diag":
                    lines = int((qs.get("lines") or ["800"])[0])
                    return self._send_json(200, read_asst_diagnostics(target.package_name, lines=lines))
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
                if path == "/api/v1/ext/input":
                    # 优先走 MAA-Meow 原生 POST /api/v1/input（RemoteService.touchDown/Move/Up，息屏 100% 可用）
                    with MeowClient(target) as client:
                        try:
                            res = client.transport.request_json("POST", "/api/v1/input", body=body, timeout=20.0)
                            return self._send_json(200, res)
                        except ApiError as api_err:
                            if api_err.status != 404:
                                raise
                    # 仅在本地单测或旧版未升级 APK 时走 dryRun / 提示升级
                    display_id = int(body.get("displayId") or 0)
                    if os.path.isdir("/data/data/com.termux"):
                        return self._send_json(
                            501,
                            {
                                "ok": False,
                                "code": "native_input_unsupported",
                                "error": "当前手机 MAA-Meow APK 尚未包含原生息屏触控接口 /api/v1/input，请先安装新版 CLI APK",
                            },
                        )
                    res = dispatch_virtual_display_input(
                        display_id or 1,
                        action=str(body.get("action") or "tap"),
                        x=body.get("x"),
                        y=body.get("y"),
                        x2=body.get("x2"),
                        y2=body.get("y2"),
                        duration_ms=int(body.get("durationMs") or body.get("duration") or 300),
                        key=body.get("key"),
                        normalized=bool(body.get("normalized", False)),
                    )
                    return self._send_json(200, res)
                if path == "/api/v1/ext/copilot/fetch_and_save":
                    code = str(body.get("code") or "").strip()
                    raw_json = str(body.get("json") or "").strip()
                    if code:
                        cid, data, content = fetch_prts_copilot(code)
                        saved_path = save_copilot_file_for_app(target.package_name, f"{cid}.json", content)
                        return self._send_json(
                            200,
                            {
                                "ok": True,
                                "id": cid,
                                "code": f"prts://{cid}",
                                "savedPath": saved_path,
                                "data": data,
                            },
                        )
                    if raw_json:
                        data = json.loads(raw_json)
                        fname = str(body.get("fileName") or f"cli_{int(time.time())}.json")
                        saved_path = save_copilot_file_for_app(target.package_name, fname, raw_json)
                        return self._send_json(
                            200,
                            {
                                "ok": True,
                                "id": 0,
                                "code": "",
                                "savedPath": saved_path,
                                "data": data,
                            },
                        )
                    return self._send_json(400, {"ok": False, "error": "需要 code 或 json 参数"})
                if path == "/api/v1/ext/copilot/auto":
                    code = str(body.get("code") or "").strip()
                    saved_path = str(body.get("savedPath") or "").strip()
                    raw_json = str(body.get("json") or "").strip()
                    data: dict[str, Any] = {}
                    cid = 0
                    if not saved_path:
                        if code:
                            cid, data, content = fetch_prts_copilot(code)
                            saved_path = save_copilot_file_for_app(target.package_name, f"{cid}.json", content)
                        elif raw_json:
                            data = json.loads(raw_json)
                            fname = str(body.get("fileName") or f"cli_{int(time.time())}.json")
                            saved_path = save_copilot_file_for_app(target.package_name, fname, raw_json)
                        else:
                            return self._send_json(400, {"ok": False, "error": "需要 code、savedPath 或 json"})

                    times = max(1, int(body.get("times") or body.get("loopTimes") or 1))
                    is_raid = bool(body.get("raid", body.get("isRaid", False)))
                    formation = bool(body.get("formation", True))
                    use_support = bool(body.get("support", body.get("useSupportUnit", False)))
                    support_usage = int(body.get("supportUnitUsage") or (1 if use_support else 0))
                    ignore_req = bool(body.get("ignoreRequirements", body.get("ignoreReq", False)))
                    use_potion = bool(body.get("useSanityPotion", False))
                    add_trust = bool(body.get("addTrust", False))
                    include_startup = bool(body.get("wakeup", True))
                    client_type = str(body.get("clientType") or body.get("client") or "").strip() or None
                    force = bool(body.get("force", True))

                    raw_tasks: list[dict[str, Any]] = []
                    if include_startup:
                        startup_params: dict[str, Any] = {"start_game_enabled": True}
                        if client_type:
                            startup_params["client_type"] = client_type
                        raw_tasks.append({"type": "StartUp", "params": startup_params})

                    # 支持原生 MaaCore 导航模板（navTasks / navTemplate / navActivity+navZone），全程息屏可用
                    nav_tasks: list[str] = [
                        str(x).strip() for x in (body.get("navTasks") or []) if str(x).strip()
                    ]
                    nav_template = body.get("navTemplate")
                    nav_activity = body.get("navActivity")
                    nav_zone = body.get("navZone")
                    stage_hint = str(body.get("stageCode") or "").strip()

                    if nav_activity and not nav_template:
                        act_list = (
                            [str(x) for x in nav_activity]
                            if isinstance(nav_activity, list)
                            else [x.strip() for x in str(nav_activity).split(",") if x.strip()]
                        )
                        zone_list = (
                            [str(x) for x in nav_zone]
                            if isinstance(nav_zone, list)
                            else ([x.strip() for x in str(nav_zone).split(",") if x.strip()] if nav_zone else [])
                        )
                        gen_tpl, gen_entry = build_activity_nav_template(
                            activity_names=act_list,
                            zone_names=zone_list,
                            stage_code=stage_hint,
                        )
                        nav_template = gen_tpl
                        if not nav_tasks:
                            nav_tasks = gen_entry

                    copilot_list = [
                        {"id": i, "filename": saved_path, "is_raid": is_raid}
                        for i in range(times)
                    ]

                    with MeowClient(target) as client:
                        if isinstance(nav_template, dict) and nav_template:
                            client.transport.request_json(
                                "POST",
                                "/api/v1/overrides/tasks",
                                body={"mode": "merge", "enabled": True, "tasks": nav_template},
                                timeout=20.0,
                            )
                        for nt in nav_tasks:
                            raw_tasks.append({"type": "Custom", "params": {"task_names": [nt]}})
                        raw_tasks.append(
                            {
                                "type": "Copilot",
                                "params": {
                                    "copilot_list": copilot_list,
                                    "formation": formation,
                                    "support_unit_usage": support_usage,
                                    "add_trust": add_trust,
                                    "ignore_requirements": ignore_req,
                                    "loop_times": 1,
                                    "use_sanity_potion": use_potion,
                                },
                            }
                        )
                        payload: dict[str, Any] = {"tasks": raw_tasks, "force": force}
                        if client_type:
                            payload["clientType"] = client_type
                        res = client.transport.request_json("POST", "/api/v1/raw", body=payload, timeout=60.0)
                    res["savedPath"] = saved_path
                    if cid:
                        res["code"] = f"prts://{cid}"
                    if data:
                        res["stageName"] = data.get("stage_name", "")
                        res["title"] = (data.get("doc") or {}).get("title", "")
                    res["raid"] = is_raid
                    res["times"] = times
                    if nav_tasks:
                        res["navTasks"] = nav_tasks
                    return self._send_json(200, res)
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
