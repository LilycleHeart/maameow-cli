"""人类友好的终端输出格式化工具（所有命令同时支持 --json 原始输出）。"""
from __future__ import annotations

import json
from typing import Any


def dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def fmt_doctor(d: dict[str, Any]) -> str:
    lines = [
        f"MAA-Meow 版本: {d.get('appVersion', '?')} (code={d.get('appVersionCode', '?')})",
        f"MaaCore 版本 : {d.get('maaCoreVersion') or '(未标记)'}",
        f"资源版本     : {d.get('resourceVersion') or '(未知)'}",
        f"运行模式     : {d.get('runMode', '?')}",
        f"提权后端     : {d.get('configuredBackend', '?')} -> {d.get('remoteState', '?')}"
        + (f" ({d.get('connectedBackend')})" if d.get("connectedBackend") else ""),
        f"当前状态     : {d.get('executionState', '?')} | 活跃配置: {d.get('activeProfileId', '')}",
        f"默认客户端   : {d.get('activeClientType', '?')}",
        f"外置目录     : {d.get('rootDir', '')}",
    ]
    clients = d.get("installedClients") or {}
    if clients:
        installed = [k for k, v in clients.items() if isinstance(v, dict) and v.get("installed") is True]
        lines.append("已安装客户端 : " + (", ".join(installed) if installed else "(未检测到或提权服务未连接)"))
    return "\n".join(lines)


def fmt_status(d: dict[str, Any]) -> str:
    state = d.get("state", "?")
    running = "运行中" if d.get("running") else "空闲"
    lines = [
        f"状态     : {state} ({running})",
        f"模式/提权: {d.get('runMode', '?')} | {d.get('remoteState', '?')}",
        f"当前配置 : {d.get('activeProfileName') or '(无)'} [{d.get('activeProfileId', '')}] | 客户端: {d.get('clientType', '?')}",
    ]
    if "screenInteractive" in d:
        scr = "亮屏/可交互" if d.get("screenInteractive") else "息屏/休眠"
        lock = "已锁屏" if d.get("keyguardLocked") else "未锁屏"
        managed = " (CLI硬件关屏保活中)" if d.get("headlessWakeManaged") else ""
        lines.append(f"屏幕状态 : {scr} | {lock}{managed}")
    vd = d.get("backgroundDisplayId", -1)
    if vd and vd > 0:
        lines.append(f"虚拟屏   : displayId={vd} ({d.get('backgroundDisplayPackage') or '未知包名'})")

    tasks = d.get("tasks") or []
    if tasks:
        lines.append("任务队列 :")
        for t in tasks:
            name = t.get("displayName") or t.get("taskChain") or "?"
            lines.append(f"  - [{t.get('status', '?')}] #{t.get('taskId', '?')} {name}")

    logs = d.get("recentLogs") or []
    if logs:
        lines.append("最近日志 :")
        for item in logs[-5:]:
            lines.append(f"  {fmt_log_line(item)}")
    return "\n".join(lines)


def fmt_log_line(item: dict[str, Any]) -> str:
    t = item.get("time") or ""
    lv = item.get("level") or "INFO"
    content = item.get("content") or ""
    return f"[{t}] [{lv}] {content}"


def fmt_capabilities(d: dict[str, Any], detail_type: str | None = None) -> str:
    task_types = d.get("taskTypes") or []
    if detail_type:
        key = detail_type.strip().lower()
        match = None
        for t in task_types:
            if key in (
                str(t.get("type", "")).lower(),
                str(t.get("enum", "")).lower(),
                str(t.get("fullType", "")).lower(),
            ):
                match = t
                break
        if not match:
            raw_match = None
            for r in d.get("rawTaskTypes") or []:
                if key in (str(r.get("value", "")).lower(), str(r.get("enum", "")).lower()):
                    raw_match = r
                    break
            if raw_match:
                val = raw_match.get("value")
                hint = (
                    "提示：抄作业请优先用 `meow copilot auto <prts://id> --raid --nav-activity <活动> --nav-zone <分区> --stage-code <关卡>`，"
                    "或通过 `meow raw Copilot '{...}'` 传底层参数。"
                    if str(val).lower() == "copilot"
                    else f"提示：这是底层 MaaCore 任务类型，请使用 `meow raw {val} '<json>'` 调用。"
                )
                return f"原生 MaaTaskType: {val} (enum={raw_match.get('enum')})\n{hint}"
            return f"未找到任务类型: {detail_type}"
        lines = [
            f"任务类型: {match.get('type')} ({match.get('displayName')})",
            f"枚举/全名: {match.get('enum')} | {match.get('fullType')}",
            "字段列表:",
        ]
        for fname, finfo in (match.get("fields") or {}).items():
            ftype = finfo.get("type", "?")
            fdef = json.dumps(finfo.get("default"), ensure_ascii=False)
            lines.append(f"  - {fname} ({ftype}) = {fdef}")
        return "\n".join(lines)

    lines = [f"可用任务类型（共 {len(task_types)} 种，动态来自上游 TaskTypeInfo）："]
    for t in task_types:
        fields = list((t.get("fields") or {}).keys())
        preview = ", ".join(fields[:6]) + (f" ...(+{len(fields) - 6})" if len(fields) > 6 else "")
        lines.append(f"  - {t.get('type'):<16} {t.get('displayName', ''):<10} | 字段: {preview}")

    raw_types = [r.get("value") for r in (d.get("rawTaskTypes") or [])]
    if raw_types:
        lines.append("")
        lines.append("原生 MaaTaskType (meow raw): " + ", ".join(str(x) for x in raw_types))
    return "\n".join(lines)


def fmt_profiles(d: dict[str, Any]) -> str:
    profiles = d.get("profiles") or []
    if not profiles:
        return "（无配置档）"
    lines = ["配置档列表："]
    for p in profiles:
        mark = "▶" if p.get("active") else " "
        tasks = " → ".join(t.get("name") or t.get("type") or "?" for t in (p.get("tasks") or []))
        lines.append(f"{mark} {p.get('name')} ({p.get('id')})")
        if tasks:
            lines.append(f"    任务: {tasks}")
    return "\n".join(lines)


def fmt_operbox(d: dict[str, Any], rarity_filter: int | None = None) -> str:
    data = d.get("data") or {}
    owned = data.get("owned") or []
    if not d.get("hasSynced") and not owned:
        return "干员箱尚未同步，请先运行 `meow run scan --operbox`。"
    if rarity_filter is not None:
        owned = [o for o in owned if int(o.get("rarity") or 0) == rarity_filter]
    six = [o for o in owned if int(o.get("rarity") or 0) == 6]
    five = [o for o in owned if int(o.get("rarity") or 0) == 5]
    lines = [
        f"干员箱（配置档 {d.get('profileId', '')}）：已拥有 {d.get('ownedCount', len(owned))} 名，"
        f"未拥有 {d.get('notOwnedCount', 0)} 名（当前展示 {len(owned)} 名）"
    ]
    if rarity_filter is not None:
        names = [f"{o.get('name')}(精{o.get('elite', 0)} {o.get('level', 0)}级)" for o in owned]
        lines.append(f"{rarity_filter}★: " + ("、".join(names) if names else "(无)"))
    else:
        if six:
            lines.append("6★: " + "、".join(str(o.get("name")) for o in six))
        if five:
            lines.append("5★: " + "、".join(str(o.get("name")) for o in five[:40]))
    return "\n".join(lines)


def fmt_depot(d: dict[str, Any], top: int = 30) -> str:
    data = d.get("data") or {}
    items = data.get("items") or {}
    if not d.get("hasSynced") and not items:
        return "仓库尚未同步，请先运行 `meow run scan --depot`。"
    ranked = sorted(items.items(), key=lambda kv: -int(kv[1] or 0))[:top]
    lines = [f"仓库库存（配置档 {d.get('profileId', '')}）：共 {len(items)} 种物品，前 {len(ranked)} 项："]
    for item_id, count in ranked:
        lines.append(f"  - {item_id}: {count}")
    return "\n".join(lines)


def fmt_copilot_search(d: dict[str, Any]) -> str:
    items = d.get("items") or []
    lines = [f"PRTS 作业搜索结果（第 {d.get('page', 1)} 页，共 {d.get('total', len(items))} 条）："]
    for it in items:
        lines.append(
            f"  - {it.get('code'):<14} [{it.get('stageName') or '?'}] {it.get('title') or '(无标题)'} "
            f"(by {it.get('uploader') or '?'}, 👍{it.get('like', 0)}, 👁{it.get('views', 0)})"
        )
    return "\n".join(lines)


def fmt_copilot_inspect(d: dict[str, Any]) -> str:
    lines = [
        f"作业: {d.get('code') or '(本地 JSON)'} | 关卡: {d.get('stageName') or '?'} | 类型: {d.get('type') or 'Copilot'}",
        f"标题: {d.get('title') or '(无)'}",
        f"干员 ({d.get('operatorCount', 0)}):",
    ]
    for op in d.get("operators") or []:
        promo = ""
        if "elite" in op:
            promo = f" 精{op['elite']} Lv.{op.get('level', 0)}"
        lines.append(f"  - {op.get('name')} (技能{op.get('skill', 1)}{promo})")
    for grp in d.get("groups") or []:
        lines.append(f"  - [组] {grp.get('name')}: {', '.join(grp.get('operators') or [])}")
    return "\n".join(lines)


def fmt_schedules(d: dict[str, Any]) -> str:
    items = d.get("schedules") or []
    if not items:
        return "（无定时策略）"
    lines = ["定时策略："]
    for s in items:
        flag = "ON " if s.get("enabled") else "OFF"
        nxt = s.get("nextTrigger") or "未排期"
        last = s.get("lastResult") or "-"
        lines.append(f"  [{flag}] {s.get('name')} ({s.get('id')}) | 下次: {nxt} | 上次结果: {last}")
    return "\n".join(lines)
