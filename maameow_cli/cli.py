"""MAA-Meow 跨端命令行入口（meow / maameow）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from maameow_cli import __version__
from maameow_cli.client import MeowClient
from maameow_cli.compat_bridge import make_compat_server
from maameow_cli.config import (
    TargetConfig,
    default_config_path,
    load_config_file,
    resolve_target,
    save_config_file,
)
from maameow_cli.formatters import (
    dump_json,
    fmt_capabilities,
    fmt_copilot_inspect,
    fmt_copilot_search,
    fmt_depot,
    fmt_doctor,
    fmt_log_line,
    fmt_operbox,
    fmt_profiles,
    fmt_schedules,
    fmt_status,
)
from maameow_cli.transport import ApiError, SseEvent, TransportError


def _emit(data: Any, as_json: bool, formatter=None) -> None:
    if as_json or formatter is None:
        print(dump_json(data))
    else:
        print(formatter(data))


def _print_sse_event(ev: SseEvent, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"event": ev.event, "id": ev.event_id, "data": ev.data}, ensure_ascii=False), flush=True)
        return
    if ev.event == "log":
        print(fmt_log_line(ev.data), flush=True)
    elif ev.event == "state":
        print(f"[STATE] {ev.data.get('state')}", flush=True)
    elif ev.event == "snapshot":
        print(f"[SNAPSHOT] state={ev.data.get('state')} running={ev.data.get('running')}", flush=True)


def _target_from_args(args: argparse.Namespace) -> TargetConfig:
    return resolve_target(
        target_name=args.target,
        transport=args.transport,
        url=args.url,
        host=args.host,
        port=args.port,
        token=args.token,
        package_name=args.package_name,
        adb_serial=args.adb_serial,
        adb_bin=args.adb_bin,
        ssh_host=args.ssh_host,
        ssh_port=args.ssh_port,
        auto_wake=not args.no_auto_wake if args.no_auto_wake else None,
        timeout=args.timeout,
        config_path=Path(args.config_file) if args.config_file else None,
    )


# ---------------------------------------------------------------- 子命令处理

def cmd_doctor(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        data = client.doctor()
    _emit(data, args.as_json, fmt_doctor)
    return 0 if data.get("ok") else 1


def cmd_status(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.watch:
            try:
                for ev in client.stream_events():
                    _print_sse_event(ev, args.as_json)
            except KeyboardInterrupt:
                return 0
            return 0
        data = client.status()
    _emit(data, args.as_json, fmt_status)
    return 0


def cmd_caps(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        data = client.capabilities()
    _emit(data, args.as_json, lambda d: fmt_capabilities(d, detail_type=args.task_type))
    return 0


def _build_daily_tasks(args: argparse.Namespace) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    if not args.no_wakeup:
        wake_params: dict[str, Any] = {}
        if args.client:
            wake_params["clientType"] = args.client
        tasks.append({"type": "WakeUp", "params": wake_params})
    if not args.no_recruit:
        tasks.append({"type": "Recruit", "params": {}})
    if not args.no_infrast:
        tasks.append({"type": "Infrast", "params": {}})
    if not args.no_fight:
        fight_params: dict[str, Any] = {}
        if args.stage:
            fight_params["stage1"] = args.stage
        if args.times is not None:
            fight_params["hasTimesLimited"] = True
            fight_params["maxTimes"] = args.times
        if args.medicine is not None and args.medicine > 0:
            fight_params["useMedicine"] = True
            fight_params["medicineNumber"] = args.medicine
        tasks.append({"type": "Fight", "params": fight_params})
    if not args.no_mall:
        tasks.append({"type": "Mall", "params": {}})
    if not args.no_award:
        tasks.append({"type": "Award", "params": {}})
    return tasks


def _maybe_wait(client: MeowClient, args: argparse.Namespace, start_resp: dict[str, Any]) -> int:
    if not args.wait:
        _emit(start_resp, args.as_json)
        return 0 if start_resp.get("ok") else 1
    if not start_resp.get("ok"):
        _emit(start_resp, args.as_json)
        return 1
    if not args.as_json:
        print(f"已启动任务，正在订阅实时日志（按 Ctrl+C 退出等待，不中止任务）...", flush=True)
    try:
        wait_res = client.wait_until_idle(
            timeout=args.wait_timeout,
            on_event=lambda ev: _print_sse_event(ev, args.as_json),
        )
    except KeyboardInterrupt:
        return 130
    combined = {"start": start_resp, "wait": wait_res}
    if args.as_json:
        print(dump_json(combined))
    else:
        print(f"任务结束：finalState={wait_res.get('finalState')} (ok={wait_res.get('ok')})")
    return 0 if wait_res.get("ok") else 1


def cmd_run(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    preset = args.run_preset
    with MeowClient(target) as client:
        if preset == "daily":
            tasks = _build_daily_tasks(args)
            res = client.run_tasks(
                tasks,
                client_type=args.client,
                force=args.force,
                allow_default_consumables=args.allow_default_consumables,
                label="cli-daily",
            )
            return _maybe_wait(client, args, res)

        if preset == "fight":
            fight_params: dict[str, Any] = {"stage1": args.stage}
            if args.times is not None:
                fight_params["hasTimesLimited"] = True
                fight_params["maxTimes"] = args.times
            if args.medicine is not None and args.medicine > 0:
                fight_params["useMedicine"] = True
                fight_params["medicineNumber"] = args.medicine
            tasks: list[dict[str, Any]] = []
            if not args.no_wakeup:
                tasks.append({"type": "WakeUp", "params": {"clientType": args.client} if args.client else {}})
            tasks.append({"type": "Fight", "params": fight_params})
            res = client.run_tasks(tasks, client_type=args.client, force=args.force, label=f"cli-fight-{args.stage}")
            return _maybe_wait(client, args, res)

        if preset == "scan":
            operbox = args.operbox or (not args.operbox and not args.depot)
            depot = args.depot
            tasks = []
            if not args.no_wakeup:
                tasks.append({"type": "WakeUp", "params": {"clientType": args.client} if args.client else {}})
            tasks.append(
                {
                    "type": "UserDataUpdate",
                    "params": {
                        "updateOperBox": operbox,
                        "updateDepot": depot,
                        "triggerInterval": "EVERY_TIME",
                    },
                }
            )
            res = client.run_tasks(tasks, client_type=args.client, force=args.force, label="cli-scan")
            return _maybe_wait(client, args, res)

        # 通用 run：--tasks-json / --tasks-file / --profile
        if args.tasks_json or args.tasks_file:
            raw = args.tasks_json or Path(args.tasks_file).read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed = [parsed]
            res = client.run_tasks(
                parsed,
                client_type=args.client,
                force=args.force,
                allow_default_consumables=args.allow_default_consumables,
                label=args.label,
            )
            return _maybe_wait(client, args, res)

        res = client.run_profile(
            args.profile,
            force=args.force,
            from_node_id=args.from_node,
            label=args.label,
        )
        return _maybe_wait(client, args, res)


def cmd_raw(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    raw_params = args.params_json
    if args.params_file:
        raw_params = Path(args.params_file).read_text(encoding="utf-8")
    parsed_params: Any = json.loads(raw_params) if raw_params else {}
    with MeowClient(target) as client:
        res = client.run_raw(args.task_type, parsed_params, client_type=args.client, force=args.force)
        return _maybe_wait(client, args, res)


def cmd_stop(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        res = client.stop(close_game=args.close_game)
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_profile(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        action = args.profile_cmd
        if action == "list":
            res = client.list_profiles()
            _emit(res, args.as_json, fmt_profiles)
            return 0
        if action == "show":
            res = client.get_profile(args.id_or_name)
            _emit(res, args.as_json)
            return 0
        if action == "create":
            res = client.create_profile(args.name)
            _emit(res, args.as_json)
            return 0
        if action == "switch":
            res = client.switch_profile(args.id_or_name)
            _emit(res, args.as_json)
            return 0
        if action == "rename":
            res = client.update_profile(args.id_or_name, name=args.new_name)
            _emit(res, args.as_json)
            return 0
        if action == "delete":
            res = client.delete_profile(args.id_or_name)
            _emit(res, args.as_json)
            return 0
    return 2


def cmd_copilot(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        action = args.copilot_cmd
        if action == "search":
            kw = args.keyword or ""
            lvl = args.level or ""
            # 兼容只传位置参数为关卡代号（如 UR-EX-8）且传了 --raid 的习惯用法
            if getattr(args, "raid", False) and not lvl and kw:
                lvl, kw = kw, ""
            res = client.search_copilot(
                keyword=kw,
                level=lvl,
                operator=args.operator or "",
                page=args.page,
                limit=args.limit,
            )
            if getattr(args, "raid", False) and isinstance(res.get("items"), list):
                items = res["items"]
                raid_items = [
                    it for it in items
                    if any(w in (str(it.get("title") or "") + " " + str(it.get("stageName") or "")) for w in ("突袭", "难", "EX", "通用", "均可"))
                ]
                if raid_items:
                    res = dict(res, items=raid_items)
            _emit(res, args.as_json, fmt_copilot_search)
            return 0
        if action == "inspect":
            code, raw_json = _resolve_copilot_source(args.source)
            res = client.inspect_copilot(code=code, raw_json=raw_json)
            _emit(res, args.as_json, fmt_copilot_inspect)
            return 0
        if action == "run":
            code, raw_json = _resolve_copilot_source(args.source)
            file_name = Path(args.source).name if raw_json else ""
            res = client.run_copilot(
                code=code,
                raw_json=raw_json,
                file_name=file_name,
                task_type=args.task_type or "",
                client_type=args.client,
                formation=args.formation,
                add_trust=args.add_trust,
                ignore_requirements=args.ignore_requirements,
                use_sanity_potion=args.use_sanity_potion,
                loop_times=args.times,
                force=args.force,
            )
            return _maybe_wait(client, args, res)
        if action == "auto":
            code, raw_json = _resolve_copilot_source(args.source)
            body: dict[str, Any] = {
                "raid": bool(args.raid),
                "times": max(1, int(args.times or 1)),
                "formation": True if args.formation is None else bool(args.formation),
                "support": bool(args.support),
                "ignoreRequirements": bool(args.ignore_requirements),
                "useSanityPotion": bool(args.use_sanity_potion),
                "wakeup": not bool(args.no_wakeup),
                "force": bool(args.force),
            }
            if code:
                body["code"] = code
            if raw_json:
                body["json"] = raw_json
                body["fileName"] = Path(args.source).name
            if args.client:
                body["clientType"] = args.client
            if args.nav_tasks:
                body["navTasks"] = list(args.nav_tasks)
            if args.nav_activity:
                body["navActivity"] = args.nav_activity
            if args.nav_zone:
                body["navZone"] = args.nav_zone
            if args.stage_code:
                body["stageCode"] = args.stage_code
            res = client.transport.request_json("POST", "/api/v1/ext/copilot/auto", body=body, timeout=60.0)
            return _maybe_wait(client, args, res)
    return 2


def _resolve_copilot_source(source: str) -> tuple[str, str]:
    trimmed = source.strip()
    if "://" in trimmed:
        return trimmed, ""
    try:
        p = Path(trimmed)
        if p.is_file():
            return "", p.read_text(encoding="utf-8")
    except OSError:
        pass
    return trimmed, ""


def cmd_data(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.data_cmd == "operbox":
            res = client.get_operbox(args.profile_id)
            if args.export:
                Path(args.export).write_text(dump_json(res.get("data")), encoding="utf-8")
            _emit(res, args.as_json, lambda d: fmt_operbox(d, rarity_filter=args.rarity))
            return 0
        if args.data_cmd == "depot":
            res = client.get_depot(args.profile_id)
            if args.export:
                Path(args.export).write_text(dump_json(res.get("data")), encoding="utf-8")
            _emit(res, args.as_json, lambda d: fmt_depot(d, top=args.top))
            return 0
    return 2


def cmd_logs(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.follow:
            initial = client.get_logs(tail=args.tail)
            logs = initial.get("logs") or []
            for item in logs:
                if args.as_json:
                    print(json.dumps(item, ensure_ascii=False), flush=True)
                else:
                    print(fmt_log_line(item), flush=True)
            since_id = int(initial.get("lastId") or 0)
            try:
                for ev in client.stream_events(since_log_id=since_id):
                    if ev.event in ("log", "state"):
                        _print_sse_event(ev, args.as_json)
            except KeyboardInterrupt:
                return 0
            return 0

        res = client.get_logs(tail=args.tail, since_id=args.since_id)
    if args.as_json:
        print(dump_json(res))
    else:
        for item in res.get("logs") or []:
            print(fmt_log_line(item))
    return 0


def cmd_screenshot(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        img = client.screenshot()
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(img)
    payload = {"ok": True, "path": str(out.resolve()), "bytes": len(img)}
    _emit(payload, args.as_json, lambda d: f"已保存虚拟屏截图: {d['path']} ({d['bytes']} bytes)")
    return 0


def cmd_input(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    body: dict[str, Any] = {
        "action": args.input_cmd,
        "normalized": bool(getattr(args, "normalized", False)),
    }
    for k in ("x", "y", "x2", "y2", "key"):
        v = getattr(args, k, None)
        if v is not None:
            body[k] = v
    if getattr(args, "duration", None) is not None:
        body["durationMs"] = int(args.duration)
    with MeowClient(target) as client:
        res = client.transport.request_json("POST", "/api/v1/input", body=body, timeout=20.0)
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_overrides(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.overrides_cmd == "get":
            res = client.transport.request_json("GET", "/api/v1/overrides/tasks", timeout=15.0)
        elif args.overrides_cmd == "merge":
            tasks = json.loads(args.tasks_json)
            res = client.transport.request_json(
                "POST",
                "/api/v1/overrides/tasks",
                body={"mode": "merge", "enabled": True, "tasks": tasks},
                timeout=20.0,
            )
        elif args.overrides_cmd == "delete":
            res = client.transport.request_json(
                "POST",
                "/api/v1/overrides/tasks",
                body={"mode": "merge", "enabled": True, "deleteKeys": list(args.keys)},
                timeout=20.0,
            )
        else:
            return 2
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_schedule(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.schedule_cmd == "list":
            res = client.list_schedules()
            _emit(res, args.as_json, fmt_schedules)
            return 0
        if args.schedule_cmd in ("enable", "disable"):
            res = client.set_schedule_enabled(args.schedule_id, args.schedule_cmd == "enable")
            _emit(res, args.as_json)
            return 0
    return 2


def cmd_resource(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.resource_cmd == "status":
            res = client.resource_status()
        elif args.resource_cmd == "check":
            res = client.check_resource_update()
        elif args.resource_cmd == "update":
            res = client.download_resource_update(args.source)
        elif args.resource_cmd == "hot-update":
            body = {"clientType": args.client} if getattr(args, "client", None) else {}
            res = client.transport.request_json("POST", "/api/v1/resource/hot-update", body=body, timeout=35.0)
        else:
            return 2
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_game(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.game_cmd == "launch":
            res = client.launch_game(args.client)
        elif args.game_cmd == "close":
            res = client.close_game(args.client)
        else:
            return 2
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_settings(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    with MeowClient(target) as client:
        if args.settings_cmd == "get":
            res = client.get_settings()
        elif args.settings_cmd == "set":
            res = client.update_settings(
                run_mode=args.run_mode,
                mute_on_game_launch=args.mute_on_game_launch,
            )
        else:
            return 2
    _emit(res, args.as_json)
    return 0 if res.get("ok") else 1


def cmd_config(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config_file) if args.config_file else default_config_path()
    store = load_config_file(cfg_path)
    if args.config_cmd == "show":
        resolved = _target_from_args(args).to_dict()
        if resolved.get("token"):
            resolved["token"] = resolved["token"][:6] + "..." + resolved["token"][-4:]
        _emit({"configFile": str(cfg_path), "resolvedTarget": resolved, "store": store}, True)
        return 0
    if args.config_cmd == "set":
        name = args.name or store.get("default_target") or "default"
        cur = TargetConfig.from_dict((store.get("targets") or {}).get(name) or {})
        if args.set_transport:
            cur.transport = args.set_transport
        if args.set_url is not None:
            cur.url = args.set_url
        if args.set_host is not None:
            cur.host = args.set_host
        if args.set_port is not None:
            cur.port = args.set_port
        if args.set_token is not None:
            cur.token = args.set_token
        if args.set_adb_serial is not None:
            cur.adb_serial = args.set_adb_serial
        if args.set_ssh_host is not None:
            cur.ssh_host = args.set_ssh_host
        if args.set_ssh_port is not None:
            cur.ssh_port = args.set_ssh_port
        if args.set_package is not None:
            cur.package_name = args.set_package
        store.setdefault("targets", {})[name] = cur.to_dict()
        if args.make_default:
            store["default_target"] = name
        saved = save_config_file(store, cfg_path)
        _emit({"ok": True, "configFile": str(saved), "target": name}, args.as_json)
        return 0
    return 2


def cmd_serve_compat(args: argparse.Namespace) -> int:
    target = _target_from_args(args)
    server = make_compat_server(target, listen_host=args.listen_host, listen_port=args.listen_port)
    print(
        f"[maameow-cli] 兼容桥已启动: http://{args.listen_host}:{args.listen_port} -> "
        f"transport={target.transport} ({target.url or f'{target.host}:{target.port}'})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- 参数树构造

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meow",
        description="MAA-Meow 跨端命令行工具（支持手机 Termux 本地 / PC ADB / 远程 HTTP / SSH 隧道）",
    )
    parser.add_argument("--version", action="version", version=f"maameow-cli {__version__}")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    parser.add_argument("--config-file", default="", help="指定本地配置文件路径")
    parser.add_argument("--target", default=None, help="选择配置中的目标设备名")
    parser.add_argument("--transport", choices=["local", "adb", "http", "ssh"], default=None, help="连接方式")
    parser.add_argument("--url", default=None, help="远程 HTTP/HTTPS 服务地址（如 http://192.168.1.5:39002）")
    parser.add_argument("--host", default=None, help="服务端主机地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="服务端端口（默认 39002）")
    parser.add_argument("--token", default=None, help="Bearer 认证 Token（local/adb/ssh 模式可自动读取）")
    parser.add_argument("--pkg", dest="package_name", default=None, help="MAA-Meow 包名（默认 com.aliothmoon.maameow）")
    parser.add_argument("--adb-serial", default=None, help="ADB 设备序列号（指定后自动启用 adb 传输）")
    parser.add_argument("--adb-bin", default=None, help="自定义 adb 可执行文件路径")
    parser.add_argument("--ssh-host", default=None, help="SSH 跳板/手机地址（指定后自动启用 ssh 隧道）")
    parser.add_argument("--ssh-port", type=int, default=None, help="SSH 端口")
    parser.add_argument("--no-auto-wake", action="store_true", help="ADB 模式下不自动拉起 MAA-Meow")
    parser.add_argument("--timeout", type=float, default=None, help="单次 HTTP 请求超时秒数")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="环境与提权状态完整自检")
    p_doc.set_defaults(func=cmd_doctor)

    # status
    p_st = sub.add_parser("status", help="查看当前运行状态与进度")
    p_st.add_argument("--watch", action="store_true", help="通过 SSE 持续订阅状态与日志变化")
    p_st.set_defaults(func=cmd_status)

    # caps
    p_cap = sub.add_parser("caps", help="查看上游动态暴露的全部任务类型与参数模板")
    p_cap.add_argument("task_type", nargs="?", default=None, help="可选：查看单个任务类型的全部字段与默认值")
    p_cap.set_defaults(func=cmd_caps)

    # run
    p_run = sub.add_parser("run", help="执行配置档或临时任务链（支持 daily / fight / scan 快捷子命令）")
    p_run.add_argument("--profile", default=None, help="按 ID 或名称运行已有配置档")
    p_run.add_argument("--tasks-json", default="", help="临时任务链 JSON 数组")
    p_run.add_argument("--tasks-file", default="", help="从 JSON 文件读取临时任务链")
    p_run.add_argument("--client", default=None, help="覆盖游戏客户端（Official/Bilibili/YoStarEN/JP/KR/txwy）")
    p_run.add_argument("--from-node", default=None, help="从指定节点 ID 起执行")
    p_run.add_argument("--label", default=None, help="本次运行标签")
    p_run.add_argument("--force", action="store_true", help="若当前在运行则先中断再启动")
    p_run.add_argument("--allow-default-consumables", action="store_true", help="关闭理智药/源石安全阀")
    p_run.add_argument("--wait", action="store_true", help="阻塞并通过 SSE 输出实时日志直到结束")
    p_run.add_argument("--wait-timeout", type=float, default=3600.0, help="等待超时秒数（默认 3600）")
    p_run.set_defaults(func=cmd_run, run_preset=None)

    run_sub = p_run.add_subparsers(dest="run_preset")

    p_daily = run_sub.add_parser("daily", help="一键清日常（唤醒→公招→基建→刷图→信用→奖励）")
    p_daily.add_argument("--client", default=None)
    p_daily.add_argument("--stage", default="", help="作战关卡（如 1-7、CE-6）")
    p_daily.add_argument("--times", type=int, default=None, help="最大作战次数")
    p_daily.add_argument("--medicine", type=int, default=0, help="使用理智药数量")
    p_daily.add_argument("--no-wakeup", action="store_true")
    p_daily.add_argument("--no-recruit", action="store_true")
    p_daily.add_argument("--no-infrast", action="store_true")
    p_daily.add_argument("--no-fight", action="store_true")
    p_daily.add_argument("--no-mall", action="store_true")
    p_daily.add_argument("--no-award", action="store_true")
    p_daily.add_argument("--force", action="store_true")
    p_daily.add_argument("--allow-default-consumables", action="store_true")
    p_daily.add_argument("--wait", action="store_true")
    p_daily.add_argument("--wait-timeout", type=float, default=3600.0)
    p_daily.set_defaults(func=cmd_run, run_preset="daily")

    p_fight = run_sub.add_parser("fight", help="快捷刷图")
    p_fight.add_argument("--stage", required=True, help="关卡代号（如 1-7 / CE-6 / Annihilation）")
    p_fight.add_argument("--times", type=int, default=None, help="作战次数")
    p_fight.add_argument("--medicine", type=int, default=0, help="理智药数量")
    p_fight.add_argument("--client", default=None)
    p_fight.add_argument("--no-wakeup", action="store_true")
    p_fight.add_argument("--force", action="store_true")
    p_fight.add_argument("--wait", action="store_true")
    p_fight.add_argument("--wait-timeout", type=float, default=3600.0)
    p_fight.set_defaults(func=cmd_run, run_preset="fight")

    p_scan = run_sub.add_parser("scan", help="快捷干员箱 / 仓库识别")
    p_scan.add_argument("--operbox", action="store_true", help="识别干员箱")
    p_scan.add_argument("--depot", action="store_true", help="识别仓库材料")
    p_scan.add_argument("--client", default=None)
    p_scan.add_argument("--no-wakeup", action="store_true")
    p_scan.add_argument("--force", action="store_true")
    p_scan.add_argument("--wait", action="store_true")
    p_scan.add_argument("--wait-timeout", type=float, default=3600.0)
    p_scan.set_defaults(func=cmd_run, run_preset="scan")

    # raw
    p_raw = sub.add_parser("raw", help="直通底层 MaaTaskType + JSON（公招计算/小游戏/生息演算/卫戍协议）")
    p_raw.add_argument("task_type", help="MaaTaskType 名称（如 Recruit / Custom / Reclamation / StrongholdProtocol）")
    p_raw.add_argument("params_json", nargs="?", default="{}", help="传给 MaaCore 的原始 JSON 参数")
    p_raw.add_argument("--params-file", default="", help="从文件读取原始 JSON 参数")
    p_raw.add_argument("--client", default=None)
    p_raw.add_argument("--force", action="store_true")
    p_raw.add_argument("--wait", action="store_true")
    p_raw.add_argument("--wait-timeout", type=float, default=3600.0)
    p_raw.set_defaults(func=cmd_raw)

    # stop
    p_stop = sub.add_parser("stop", help="优雅停止当前运行中的任务")
    p_stop.add_argument("--close-game", action="store_true", help="停止后同时关闭后台虚拟屏游戏")
    p_stop.set_defaults(func=cmd_stop)

    # profile
    p_prof = sub.add_parser("profile", help="管理任务配置档（内存+DataStore 同步，免重启）")
    prof_sub = p_prof.add_subparsers(dest="profile_cmd", required=True)
    prof_sub.add_parser("list", help="列出所有配置档").set_defaults(func=cmd_profile)
    p_pshow = prof_sub.add_parser("show", help="查看配置档详情")
    p_pshow.add_argument("id_or_name")
    p_pshow.set_defaults(func=cmd_profile)
    p_pcreate = prof_sub.add_parser("create", help="新建配置档")
    p_pcreate.add_argument("name", nargs="?", default=None)
    p_pcreate.set_defaults(func=cmd_profile)
    p_pswitch = prof_sub.add_parser("switch", help="切换活跃配置档")
    p_pswitch.add_argument("id_or_name")
    p_pswitch.set_defaults(func=cmd_profile)
    p_prename = prof_sub.add_parser("rename", help="重命名配置档")
    p_prename.add_argument("id_or_name")
    p_prename.add_argument("new_name")
    p_prename.set_defaults(func=cmd_profile)
    p_pdel = prof_sub.add_parser("delete", help="删除配置档")
    p_pdel.add_argument("id_or_name")
    p_pdel.set_defaults(func=cmd_profile)

    # copilot
    p_cop = sub.add_parser("copilot", help="抄作业（搜索 / 预览 / 按神秘代码或本地 JSON 直接运行）")
    cop_sub = p_cop.add_subparsers(dest="copilot_cmd", required=True)
    p_csearch = cop_sub.add_parser("search", help="搜索 PRTS 作业站")
    p_csearch.add_argument("keyword", nargs="?", default="", help="标题/说明关键词")
    p_csearch.add_argument("--level", default="", help="关卡关键词")
    p_csearch.add_argument("--operator", default="", help="包含干员")
    p_csearch.add_argument("--raid", action="store_true", help="优先筛选突袭/通用作业")
    p_csearch.add_argument("--page", type=int, default=1)
    p_csearch.add_argument("--limit", type=int, default=15)
    p_csearch.set_defaults(func=cmd_copilot)

    p_cinsp = cop_sub.add_parser("inspect", help="解析并预览神秘代码或本地作业 JSON")
    p_cinsp.add_argument("source", help="神秘代码（如 prts://12345）或本地 JSON 文件路径")
    p_cinsp.set_defaults(func=cmd_copilot)

    p_crun = cop_sub.add_parser("run", help="直接启动抄作业")
    p_crun.add_argument("source", help="神秘代码（如 prts://12345）或本地 JSON 文件路径")
    p_crun.add_argument("--task-type", default="", help="可选：Copilot / SSSCopilot / ParadoxCopilot")
    p_crun.add_argument("--client", default=None)
    p_crun.add_argument("--times", type=int, default=None, help="循环次数")
    p_crun.add_argument("--formation", action=argparse.BooleanOptionalAction, default=None, help="是否自动编队")
    p_crun.add_argument("--add-trust", action=argparse.BooleanOptionalAction, default=None, help="是否追加信赖")
    p_crun.add_argument("--ignore-requirements", action=argparse.BooleanOptionalAction, default=None)
    p_crun.add_argument("--use-sanity-potion", action=argparse.BooleanOptionalAction, default=None)
    p_crun.add_argument("--force", action="store_true")
    p_crun.add_argument("--wait", action="store_true")
    p_crun.add_argument("--wait-timeout", type=float, default=3600.0)
    p_crun.set_defaults(func=cmd_copilot)

    p_cauto = cop_sub.add_parser("auto", help="自动唤醒回主页 + copilot_list 自动导航进关抄作业（推荐）")
    p_cauto.add_argument("source", help="神秘代码（如 prts://112620）或本地 JSON 文件路径")
    p_cauto.add_argument("--raid", action="store_true", help="打突袭难度")
    p_cauto.add_argument("--times", type=int, default=1, help="循环次数（默认 1）")
    p_cauto.add_argument("--client", default=None)
    p_cauto.add_argument("--formation", action=argparse.BooleanOptionalAction, default=True)
    p_cauto.add_argument("--support", action="store_true", help="开启助战（support_unit_usage=1）")
    p_cauto.add_argument("--ignore-requirements", action="store_true", help="忽略干员练度要求")
    p_cauto.add_argument("--use-sanity-potion", action="store_true", help="允许使用理智药")
    p_cauto.add_argument("--no-wakeup", action="store_true", help="不前置 StartUp 回主页")
    p_cauto.add_argument("--nav-task", dest="nav_tasks", action="append", default=[], help="在 Copilot 前通过 MaaCore Custom 执行的原生导航任务名（可多次指定）")
    p_cauto.add_argument("--nav-activity", default="", help="自动生成息屏原生导航模板：活动名关键词（逗号分隔）")
    p_cauto.add_argument("--nav-zone", default="", help="自动生成息屏原生导航模板：子分区/EX 入口关键词（逗号分隔）")
    p_cauto.add_argument("--stage-code", default="", help="目标关卡代号（如 UR-EX-8），用于导航完成检测")
    p_cauto.add_argument("--force", action="store_true")
    p_cauto.add_argument("--wait", action="store_true")
    p_cauto.add_argument("--wait-timeout", type=float, default=3600.0)
    p_cauto.set_defaults(func=cmd_copilot)

    # data
    p_data = sub.add_parser("data", help="读取结构化干员箱与仓库材料数据")
    data_sub = p_data.add_subparsers(dest="data_cmd", required=True)
    p_ob = data_sub.add_parser("operbox", help="查看干员箱")
    p_ob.add_argument("--profile-id", default=None)
    p_ob.add_argument("--rarity", type=int, default=None, help="按星级筛选（如 6）")
    p_ob.add_argument("--export", default="", help="导出完整 JSON 到文件")
    p_ob.set_defaults(func=cmd_data)

    p_dp = data_sub.add_parser("depot", help="查看仓库材料")
    p_dp.add_argument("--profile-id", default=None)
    p_dp.add_argument("--top", type=int, default=30, help="展示数量最多的前 N 项")
    p_dp.add_argument("--export", default="", help="导出完整 JSON 到文件")
    p_dp.set_defaults(func=cmd_data)

    # logs
    p_logs = sub.add_parser("logs", help="查看或实时追踪 MAA-Meow 运行日志")
    p_logs.add_argument("--tail", type=int, default=60, help="显示最近 N 条日志")
    p_logs.add_argument("--since-id", type=int, default=None)
    p_logs.add_argument("-f", "--follow", action="store_true", help="通过 SSE 持续追踪新日志")
    p_logs.set_defaults(func=cmd_logs)

    # screenshot
    p_shot = sub.add_parser("screenshot", help="抓取后台虚拟屏当前游戏画面（JPEG）")
    p_shot.add_argument("-o", "--output", default="maameow-shot.jpg", help="保存路径（默认 maameow-shot.jpg）")
    p_shot.set_defaults(func=cmd_screenshot)

    # input (virtual display touch/key)
    p_inp = sub.add_parser("input", help="向 MAA 后台虚拟屏注入原生触控/按键（不碰主屏）")
    p_inp.add_argument("--display-id", type=int, default=0, help="指定虚拟屏 displayId，默认自动从 status 获取")
    inp_sub = p_inp.add_subparsers(dest="input_cmd", required=True)
    p_tap = inp_sub.add_parser("tap", help="点击虚拟屏坐标")
    p_tap.add_argument("x", type=float)
    p_tap.add_argument("y", type=float)
    p_tap.add_argument("--normalized", action="store_true", help="使用 0~1000 归一化坐标")
    p_tap.set_defaults(func=cmd_input)
    p_swp = inp_sub.add_parser("swipe", help="滑动虚拟屏")
    p_swp.add_argument("x", type=float)
    p_swp.add_argument("y", type=float)
    p_swp.add_argument("x2", type=float)
    p_swp.add_argument("y2", type=float)
    p_swp.add_argument("--duration", type=int, default=350)
    p_swp.add_argument("--normalized", action="store_true")
    p_swp.set_defaults(func=cmd_input)
    p_key = inp_sub.add_parser("key", help="发送按键事件（如 BACK）")
    p_key.add_argument("key")
    p_key.set_defaults(func=cmd_input)

    # schedule
    p_sch = sub.add_parser("schedule", help="查看与启停定时任务策略")
    sch_sub = p_sch.add_subparsers(dest="schedule_cmd", required=True)
    sch_sub.add_parser("list", help="列出定时策略").set_defaults(func=cmd_schedule)
    p_se = sch_sub.add_parser("enable", help="启用定时策略")
    p_se.add_argument("schedule_id")
    p_se.set_defaults(func=cmd_schedule)
    p_sd = sch_sub.add_parser("disable", help="禁用定时策略")
    p_sd.add_argument("schedule_id")
    p_sd.set_defaults(func=cmd_schedule)

    # resource
    p_res = sub.add_parser("resource", help="资源版本查询与更新")
    res_sub = p_res.add_subparsers(dest="resource_cmd", required=True)
    res_sub.add_parser("status", help="查看当前资源版本与下载状态").set_defaults(func=cmd_resource)
    res_sub.add_parser("check", help="检查是否有新版资源").set_defaults(func=cmd_resource)
    p_ru = res_sub.add_parser("update", help="触发资源更新")
    p_ru.add_argument("--source", default=None, help="GITHUB 或 MIRROR_CHYAN")
    p_ru.set_defaults(func=cmd_resource)
    p_rhu = res_sub.add_parser("hot-update", help="立刻拉取最新活动关卡与热更 tasks.json")
    p_rhu.add_argument("--client", default=None)
    p_rhu.set_defaults(func=cmd_resource)

    # overrides (native MaaCore navigation templates)
    p_ovr = sub.add_parser("overrides", help="管理 MaaCore 原生任务覆写与息屏导航模板")
    ovr_sub = p_ovr.add_subparsers(dest="overrides_cmd", required=True)
    ovr_sub.add_parser("get", help="查看当前覆写任务与开关状态").set_defaults(func=cmd_overrides)
    p_om = ovr_sub.add_parser("merge", help="合并写入 MaaCore 导航模板 JSON 并热重载")
    p_om.add_argument("tasks_json", help="JSON 对象字符串")
    p_om.set_defaults(func=cmd_overrides)
    p_od = ovr_sub.add_parser("delete", help="删除指定覆写任务键并热重载")
    p_od.add_argument("keys", nargs="+")
    p_od.set_defaults(func=cmd_overrides)

    # game
    p_game = sub.add_parser("game", help="在后台虚拟屏启动或关闭游戏")
    game_sub = p_game.add_subparsers(dest="game_cmd", required=True)
    p_gl = game_sub.add_parser("launch", help="启动游戏")
    p_gl.add_argument("client", nargs="?", default=None)
    p_gl.set_defaults(func=cmd_game)
    p_gc = game_sub.add_parser("close", help="关闭游戏")
    p_gc.add_argument("client", nargs="?", default=None)
    p_gc.set_defaults(func=cmd_game)

    # settings
    p_set = sub.add_parser("settings", help="查看或修改核心运行设置")
    set_sub = p_set.add_subparsers(dest="settings_cmd", required=True)
    set_sub.add_parser("get", help="查看运行设置").set_defaults(func=cmd_settings)
    p_sset = set_sub.add_parser("set", help="修改运行设置")
    p_sset.add_argument("--run-mode", choices=["BACKGROUND", "FOREGROUND"], default=None)
    p_sset.add_argument("--mute-on-game-launch", action=argparse.BooleanOptionalAction, default=None)
    p_sset.set_defaults(func=cmd_settings)

    # config
    p_cfg = sub.add_parser("config", help="管理本地 CLI 连接配置与多设备 target")
    cfg_sub = p_cfg.add_subparsers(dest="config_cmd", required=True)
    cfg_sub.add_parser("show", help="查看当前解析后的连接配置").set_defaults(func=cmd_config)
    p_cset = cfg_sub.add_parser("set", help="保存目标设备配置")
    p_cset.add_argument("--name", default="", help="目标名（默认 default）")
    p_cset.add_argument("--make-default", action="store_true", help="设为默认目标")
    p_cset.add_argument("--transport", dest="set_transport", choices=["local", "adb", "http", "ssh"], default=None)
    p_cset.add_argument("--url", dest="set_url", default=None)
    p_cset.add_argument("--host", dest="set_host", default=None)
    p_cset.add_argument("--port", dest="set_port", type=int, default=None)
    p_cset.add_argument("--token", dest="set_token", default=None)
    p_cset.add_argument("--adb-serial", dest="set_adb_serial", default=None)
    p_cset.add_argument("--ssh-host", dest="set_ssh_host", default=None)
    p_cset.add_argument("--ssh-port", dest="set_ssh_port", type=int, default=None)
    p_cset.add_argument("--pkg", dest="set_package", default=None)
    p_cset.set_defaults(func=cmd_config)

    # serve-compat
    p_compat = sub.add_parser("serve-compat", help="启动兼容旧版 maa_bridge.py (maa-astrbot) 的本地 HTTP 适配服务")
    p_compat.add_argument("--listen-host", default="127.0.0.1")
    p_compat.add_argument("--listen-port", type=int, default=39001)
    p_compat.set_defaults(func=cmd_serve_compat)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ApiError as exc:
        if args.as_json:
            print(dump_json({"ok": False, "status": exc.status, "error": str(exc), "detail": exc.payload}))
        else:
            print(f"❌ 服务端返回错误 (HTTP {exc.status}): {exc}", file=sys.stderr)
        return 1
    except TransportError as exc:
        if args.as_json:
            print(dump_json({"ok": False, "error": str(exc)}))
        else:
            print(f"❌ 连接失败: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"❌ JSON 解析错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
