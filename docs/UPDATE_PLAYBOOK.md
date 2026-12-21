# 上游 MAA-Meow 更新最小改动跟版手册

上游 [Aliothmoon/MAA-Meow](https://github.com/Aliothmoon/MAA-Meow) 更新非常频繁。本手册说明当上游发新版本时，如何以最小改动（95% 情况下为 **0 改动**）完成跟版。

---

## 情况 1：常规更新（新活动/新干员/修复 Bug/新增任务类型或配置字段）

**预期改动量：0 行。**

### 全自动（推荐，GitHub Actions）

把本仓库推到你的 GitHub 后，工作流 [sync-and-build-cli-apk.yml](file:///D:/Agent%20project/maameow-cli/.github/workflows/sync-and-build-cli-apk.yml) 会每天自动检测上游最新 Release Tag，执行：

1. `python scripts/check_compat.py --upstream upstream-src`
2. `python scripts/apply_overlay.py --upstream upstream-src`
3. `python scripts/setup_maa_core.py --clean`
4. `./gradlew assembleRelease`（配了 keystore Secrets）或 `assembleDebug`
5. 自动发布 `<upstream-tag>-cli` Release。

也可以随时手动点击 **Run workflow** 并填入任意 `upstream_ref`（如 `v0.31.0` 或 `main`）。

### 本地一条命令检查与合入

```bash
python scripts/sync_upstream.py --ref v0.31.0
```

如果只对已有本地上游目录做干跑预检：

```bash
python scripts/check_compat.py --upstream /path/to/MAA-Meow
python scripts/apply_overlay.py --upstream /path/to/MAA-Meow --check
```

---

## 情况 2：上游新增了新的任务类型或现有任务新增字段

**预期改动量：0 行。**

- `MeowAdapter.capabilities()` 动态遍历 `TaskTypeInfo.entries` 并调用 `JsonUtils.common.encodeToJsonElement(TaskParamProvider.serializer(), info.defaultConfig())`。
- `meow caps` 和 `meow run --tasks-json` 会自动透出新任务与新字段，**服务端和 Python CLI 都不需要发版改动**。
- 如果你想给新任务增加中文/英文短别名，只需在 `MeowAdapter.kt` 底部的 `TASK_TYPE_ALIASES` 加 1 行即可（可选）。

---

## 情况 3：上游重构了内部类/方法签名或修改了启动锚点

当 `scripts/check_compat.py` 或 Actions 编译报错时，所有上游依赖被隔离在 **仅 2 处文件** 里：

1. **注入锚点变化**（极少发生，`MaaApplication.postCreateApplication()` 改名或 `doSyncScheduleAlarms()` 移动）：
   - 只需修改 [overlay/manifest.json](file:///D:/Agent%20project/maameow-cli/overlay/manifest.json) 里的 `anchor` 一行。
2. **内部服务签名变化**（例如 `MaaCompositionService.startCopilot` 增删了参数、`UpdateService.downloadResource` 改名等）：
   - 运行 `python scripts/check_compat.py --upstream <dir>` 会精确打印哪一个文件的哪一条签名不匹配；
   - 只需打开 [MeowAdapter.kt](file:///D:/Agent%20project/maameow-cli/overlay/app/src/main/java/com/aliothmoon/maameow/cli/MeowAdapter.kt) 调整对应几行；
   - `CliHttpServer.kt`、`CliRouter.kt`、`MeowGateway.kt` 与全部 `maameow_cli/` Python 客户端**完全无需修改**；
   - 同步更新 `scripts/check_compat.py` 中的对应正则和 `overlay/manifest.json` 的 `tested_upstream_ref`。

---

## 关于签名与数据保留（升级 APK 不丢配置）

- **使用 Debug 构建（`applicationIdSuffix = ".dev"`）**：包名为 `com.aliothmoon.maameow.dev`，可与官方原版共存测试，外置目录在 `/sdcard/Android/data/com.aliothmoon.maameow.dev/files/Maa/cli.json`（CLI 加 `--pkg com.aliothmoon.maameow.dev` 即可自动发现）。
- **使用自签名 Release 构建**：
  1. 用 `keytool` 生成一次你自己的 `.jks` 签名文件（妥善保管，后续所有版本一直用同一把 keystore，就能直接覆盖升级不丢数据）；
  2. 将 `KEYSTORE_BASE64`、`KEYSTORE_PASSWORD`、`KEY_ALIAS`、`KEY_PASSWORD` 配进 GitHub Repository Secrets；
  3. 首次从官方 APK 迁移到自签名包前，在原版 MAA-Meow 设置里点「配置备份」，卸载原版安装自签名包后再点「恢复备份」即可无损迁移全部配置档与定时策略。
