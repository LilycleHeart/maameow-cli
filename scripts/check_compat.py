#!/usr/bin/env python3
"""上游 MAA-Meow 源码静态符号兼容性预检（无需启动 Gradle，1 秒完成）。

核心价值：
  每次上游发新版时，先跑此脚本检查 MeowAdapter.kt 依赖的所有上游文件、
  锚点、类、方法名与枚举项是否仍然匹配；若上游重构了某处签名，直接精准定位，
  实现最小改动快速补上。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "overlay" / "manifest.json"


@dataclass(frozen=True)
class SymbolCheck:
    file: str
    description: str
    patterns: tuple[str, ...]


# 与 MeowAdapter.kt / CliServerBootstrap.kt / CliConfig.kt 一一对应的最小上游符号契约
SYMBOL_CHECKS: tuple[SymbolCheck, ...] = (
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/MaaApplication.kt",
        description="MaaApplication 启动注入锚点",
        patterns=(
            r"class\s+MaaApplication\s*:",
            r"private\s+fun\s+postCreateApplication\(",
            r"doSyncScheduleAlarms\(\)",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/config/MaaPathConfig.kt",
        description="MaaPathConfig 外置根目录、overlayPackFile 与 overrideTasksFile",
        patterns=(
            r"class\s+MaaPathConfig",
            r"val\s+rootDir\s*:\s*String",
            r"val\s+overlayPackFile\s*:\s*File",
            r"val\s+overrideTasksFile\s*:\s*File",
            r"fun\s+ensureOverridesTemplate\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/utils/JsonUtils.kt",
        description="JsonUtils.common 全局序列化器",
        patterns=(r"object\s+JsonUtils", r"val\s+common\s*=\s*Json"),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/model/TaskTypeInfo.kt",
        description="TaskTypeInfo 动态任务枚举",
        patterns=(
            r"enum\s+class\s+TaskTypeInfo",
            r"val\s+defaultConfig\s*:",
            r"fun\s+defaultName\(context:\s*Context\)",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/model/TaskParamProvider.kt",
        description="TaskParamProvider 多态序列化密封接口",
        patterns=(r"@Serializable", r"sealed\s+interface\s+TaskParamProvider"),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/preferences/TaskChainState.kt",
        description="TaskChainState Profile 与任务链状态管理",
        patterns=(
            r"val\s+profiles\s*:\s*StateFlow<List<TaskProfile>>",
            r"val\s+profileId\s*:\s*StateFlow<String>",
            r"val\s+isLoaded\s*:\s*StateFlow<Boolean>",
            r"val\s+clientType\s*:\s*String",
            r"suspend\s+fun\s+switchProfile\(",
            r"suspend\s+fun\s+createProfile\(",
            r"suspend\s+fun\s+removeProfile\(",
            r"suspend\s+fun\s+renameProfile\(",
            r"suspend\s+fun\s+setProfileRunDurationLimit\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/launch/StartTaskChainUseCase.kt",
        description="StartTaskChainUseCase 统一任务链启动用例",
        patterns=(
            r"class\s+StartTaskChainUseCase",
            r"suspend\s+operator\s+fun\s+invoke\(",
            r"data\s+object\s+Success\s*:\s*Result",
            r"data\s+class\s+SuccessWithoutCore\(",
            r"data\s+class\s+Failed\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/usecase/PrepareTaskStartUseCase.kt",
        description="TaskStartContext / TaskStartMode / TaskStartAcknowledgement",
        patterns=(
            r"data\s+class\s+TaskStartContext\(",
            r"enum\s+class\s+TaskStartMode",
            r"enum\s+class\s+TaskStartAcknowledgement",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/MaaCompositionService.kt",
        description="MaaCompositionService 核心执行与虚拟屏控制",
        patterns=(
            r"val\s+state\s*:\s*StateFlow<MaaExecutionState>",
            r"val\s+backgroundDisplayId\s*:\s*StateFlow<Int>",
            r"val\s+backgroundDisplayPackage\s*:\s*StateFlow<String\?>",
            r"suspend\s+fun\s+startCopilot\(",
            r"suspend\s+fun\s+prepareResources\(",
            r"suspend\s+fun\s+stop\(",
            r"suspend\s+fun\s+stopVirtualDisplay\(",
            r"suspend\s+fun\s+launchGame\(",
            r"suspend\s+fun\s+closeGame\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/CopilotManager.kt",
        description="CopilotManager 神秘代码解析、搜索与作业任务构建",
        patterns=(
            r"suspend\s+fun\s+parseFromId\(",
            r"fun\s+parseJson\(",
            r"suspend\s+fun\s+searchCopilots\(",
            r"fun\s+buildSingleTask\(",
            r"fun\s+getOperatorSummary\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/repository/CopilotRepository.kt",
        description="CopilotRepository 作业文件落盘与配置读取",
        patterns=(
            r"suspend\s+fun\s+saveCopilotJson\(",
            r"suspend\s+fun\s+saveCopilotJsonByName\(",
            r"suspend\s+fun\s+loadConfig\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/FrameSnapshotter.kt",
        description="FrameSnapshotter 虚拟屏 JPEG 截图",
        patterns=(r"fun\s+interface\s+FrameSnapshotter", r"fun\s+captureJpeg\(\)\s*:\s*ByteArray\?"),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/repository/OperBoxRepository.kt",
        description="OperBoxRepository 干员箱快照",
        patterns=(
            r"data\s+class\s+OperBoxSnapshot",
            r"fun\s+snapshotOf\(",
            r"val\s+isLoaded\s*:\s*StateFlow<Boolean>",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/repository/DepotRepository.kt",
        description="DepotRepository 仓库材料快照",
        patterns=(
            r"data\s+class\s+DepotSnapshot",
            r"fun\s+snapshotOf\(",
            r"val\s+isLoaded\s*:\s*StateFlow<Boolean>",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/MaaSessionLogger.kt",
        description="MaaSessionLogger 运行时日志流",
        patterns=(r"class\s+MaaSessionLogger", r"val\s+logs\s*:\s*StateFlow<List<LogItem>>"),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/maa/callback/TaskChainStatusTracker.kt",
        description="TaskChainStatusTracker 任务节点进度跟踪",
        patterns=(r"class\s+TaskChainStatusTracker", r"val\s+tasks\s*:\s*StateFlow<List<TaskRunInfo>>"),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/schedule/data/ScheduleStrategyRepository.kt",
        description="ScheduleStrategyRepository 定时策略仓储",
        patterns=(
            r"val\s+strategies\s*:\s*StateFlow<List<ScheduleStrategy>>",
            r"suspend\s+fun\s+getAll\(",
            r"suspend\s+fun\s+setEnabled\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/schedule/service/ScheduleAlarmManager.kt",
        description="ScheduleAlarmManager 闹钟重排与下次触发计算",
        patterns=(r"fun\s+rescheduleAll\(", r"fun\s+computeNextTrigger\("),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/update/UpdateService.kt",
        description="UpdateService 资源版本与下载更新",
        patterns=(
            r"val\s+resourceProcessState\s*:\s*StateFlow<UpdateProcessState>",
            r"suspend\s+fun\s+checkResourceUpdate\(",
            r"suspend\s+fun\s+downloadResource\(",
            r"fun\s+currentResourceVersion\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/preferences/AppSettingsManager.kt",
        description="AppSettingsManager 运行模式、覆盖开关与基础设置",
        patterns=(
            r"val\s+runMode\s*:\s*StateFlow<RunMode>",
            r"suspend\s+fun\s+setRunMode\(",
            r"val\s+startupBackend\s*:\s*StateFlow<RemoteBackend>",
            r"val\s+updateSource\s*:\s*StateFlow<UpdateSource>",
            r"val\s+muteOnGameLaunch\s*:\s*StateFlow<Boolean>",
            r"suspend\s+fun\s+setMuteOnGameLaunch\(",
            r"val\s+tasksOverrideEnabled\s*:\s*StateFlow<Boolean>",
            r"suspend\s+fun\s+setTasksOverrideEnabled\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/data/resource/HotUpdateSync.kt",
        description="HotUpdateSync 活动与任务热更新同步器",
        patterns=(
            r"class\s+HotUpdateSync",
            r"fun\s+refreshAsync\(",
            r"fun\s+stageActivity\(",
            r"val\s+revision\s*:\s*StateFlow<Int>",
            r"val\s+coreRevision\s*:\s*StateFlow<Int>",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/MaaResourceLoader.kt",
        description="MaaResourceLoader 覆写资源失效重装",
        patterns=(
            r"class\s+MaaResourceLoader",
            r"fun\s+invalidate\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/models/ClientResourceProfile.kt",
        description="ClientResourceProfile 客户端元数据档位归一化",
        patterns=(
            r"object\s+ClientResourceProfile",
            r"fun\s+metadataClient\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/aidl/com/aliothmoon/maameow/RemoteService.aidl",
        description="RemoteService 原生后台虚拟屏息屏触控、硬件关屏与保活 AIDL",
        patterns=(
            r"int\s+startVirtualDisplay\(",
            r"void\s+touchDown\(",
            r"void\s+touchMove\(",
            r"void\s+touchUp\(",
            r"boolean\s+sendKey\(",
            r"boolean\s+setDisplayPower\(",
            r"int\s+lockAndSleep\(",
            r"void\s+setUserActivityKeepAlive\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/ScreenPowerController.kt",
        description="ScreenPowerController 硬件关屏控制接口",
        patterns=(
            r"interface\s+ScreenPowerController",
            r"enum\s+class\s+Origin",
            r"\bSCHEDULE\b",
            r"fun\s+powerOff\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/domain/service/WakeUnlockEngine.kt",
        description="WakeUnlockEngine 任务结束锁屏休眠接口",
        patterns=(
            r"class\s+WakeUnlockEngine",
            r"suspend\s+fun\s+lockAndSleep\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/manager/RemoteServiceManager.kt",
        description="RemoteServiceManager 提权后端连接状态",
        patterns=(
            r"val\s+state\s*:\s*StateFlow<ServiceState>",
            r"fun\s+getInstanceOrNull\(",
            r"fun\s+connectedBackendOrNull\(",
        ),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/constant/Packages.kt",
        description="Packages 游戏客户端包名映射",
        patterns=(r"object\s+Packages", r"val\s+defaults\s*=", r"operator\s+fun\s+get\("),
    ),
    SymbolCheck(
        file="app/src/main/java/com/aliothmoon/maameow/maa/task/MaaTaskType.kt",
        description="MaaTaskType 底层 MaaCore 任务枚举",
        patterns=(r"enum\s+class\s+MaaTaskType", r"fun\s+fromValue\("),
    ),
)


def extract_task_type_entries(upstream: Path) -> list[str]:
    path = upstream / "app/src/main/java/com/aliothmoon/maameow/data/model/TaskTypeInfo.kt"
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    return re.findall(r"^\s{4}([A-Z][A-Z0-9_]+)\(", text, flags=re.MULTILINE)


def run_compat_check(upstream: Path) -> dict:
    passed = 0
    failures: list[dict] = []

    for check in SYMBOL_CHECKS:
        target = upstream / check.file
        if not target.is_file():
            failures.append(
                {
                    "file": check.file,
                    "description": check.description,
                    "reason": "file_missing",
                    "missing_patterns": list(check.patterns),
                }
            )
            continue
        text = target.read_text(encoding="utf-8")
        missing = [pat for pat in check.patterns if not re.search(pat, text)]
        if missing:
            failures.append(
                {
                    "file": check.file,
                    "description": check.description,
                    "reason": "symbol_mismatch",
                    "missing_patterns": missing,
                }
            )
        else:
            passed += 1

    # 额外检查 manifest 里的锚点是否存在
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    anchor_failures: list[dict] = []
    for inj in manifest.get("injections", []):
        target = upstream / inj["file"]
        if not target.is_file():
            anchor_failures.append({"id": inj["id"], "file": inj["file"], "reason": "file_missing"})
            continue
        text = target.read_text(encoding="utf-8")
        if inj["marker"] not in text and text.count(inj["anchor"]) != 1:
            anchor_failures.append(
                {
                    "id": inj["id"],
                    "file": inj["file"],
                    "reason": f"anchor_match_count={text.count(inj['anchor'])}",
                    "anchor": inj["anchor"],
                }
            )

    return {
        "ok": not failures and not anchor_failures,
        "upstream": str(upstream),
        "checked": len(SYMBOL_CHECKS),
        "passed": passed,
        "failures": failures,
        "anchor_failures": anchor_failures,
        "discovered_task_types": extract_task_type_entries(upstream),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验上游 MAA-Meow 源码与 CLI 适配层符号兼容性")
    parser.add_argument("--upstream", required=True, help="上游 Aliothmoon/MAA-Meow 源码目录")
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON 格式输出")
    args = parser.parse_args(argv)

    upstream = Path(args.upstream).resolve()
    if not upstream.is_dir():
        print(f"❌ 上游目录不存在: {upstream}", file=sys.stderr)
        return 2

    report = run_compat_check(upstream)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"符号兼容检查：{report['passed']}/{report['checked']} 项通过")
        if report["discovered_task_types"]:
            print("动态发现的 TaskTypeInfo:", ", ".join(report["discovered_task_types"]))
        for f in report["failures"]:
            print(f"  ❌ {f['file']} ({f['description']}): {f['reason']} -> {f['missing_patterns']}")
        for af in report["anchor_failures"]:
            print(f"  ❌ 注入锚点 {af['id']} ({af['file']}): {af['reason']}")
        if report["ok"]:
            print("✅ 全部兼容！可直接合入并构建，无需改动 MeowAdapter.kt。")
        else:
            print("⚠️ 检测到上游接口变化，请按上述精准定位更新 MeowAdapter.kt 或 manifest.json。")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
