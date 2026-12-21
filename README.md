# maameow-cli

将 Android 原生明日方舟助手 [Aliothmoon/MAA-Meow](https://github.com/Aliothmoon/MAA-Meow) 做成跨端命令行工具（CLI），并围绕 **“上游更新最小改动补上”** 设计极薄扩展层与自动化跟版工具链。

## 核心特点

- **对上游原有源码仅改 1 行**：仅在 `MaaApplication.kt` 的 `postCreateApplication()` 末尾注入 1 行启动引导；**0 修改** `AndroidManifest.xml`、`build.gradle.kts`、`libs.versions.toml`、`proguard-rules.pro`、`AppModule.kt`。
- **单点适配隔离 + 自动符号预检**：所有对 MAA-Meow 内部类的引用全部收敛在 [MeowAdapter.kt](overlay/app/src/main/java/com/aliothmoon/maameow/cli/MeowAdapter.kt)，配合 [check_compat.py](scripts/check_compat.py) 在 1 秒内完成上游升级兼容性校验。
- **新任务/新字段零改动自动透出**：直接基于上游 `TaskTypeInfo.entries` + `TaskParamProvider.serializer()` 动态导出字段模板与拼装临时任务链。
- **突破外部 Intent 边界，全能力可用**：
  - 免 Root（Shizuku 即可）、免 `force-stop`、无 30 秒倒计时、不污染用户 DataStore Profile
  - 支持 **抄作业**（`prts://` 神秘代码 / 本地 JSON / 搜索作业站）
  - 支持 **原生 `MaaTaskType` 透传**（公招计算、小游戏、生息演算、卫戍协议）
  - 支持 **后台虚拟屏实时截图**（`meow screenshot`）
  - 支持 **SSE 实时日志与 `--wait` 阻塞等待**（退出码 0/1，适配 cron / CI / Agent）
  - 支持 **结构化干员箱/仓库读取**、**Profile 管理**、**定时策略管理**、**资源更新**
- **手机本地 + 电脑远程同一套 CLI（纯 Python 标准库，零第三方依赖）**：
  - `local`：手机 Termux 本机直连，自动读取 `/sdcard/Android/data/<pkg>/files/Maa/cli.json` 的端口与 Token
  - `adb`：电脑端自动 `adb forward` + 自动拉取手机 Token + 自动拉起 App
  - `http`：局域网 / Tailscale 直连
  - `ssh`：经 SSH 临时端口转发直连手机 Termux
- **无缝兼容旧版 `maa-astrbot` 插件**：内置 `meow serve-compat`（监听 `127.0.0.1:39001`），让现有 `astrbot_plugin_maa_llm` 零代码改造平滑升级。

---

## 目录结构

```text
maameow-cli/
├── overlay/                   # MAA-Meow 极薄扩展包（新增独立包 cli/ + manifest.json）
├── scripts/
│   ├── apply_overlay.py       # 幂等合入 / --check / --revert
│   ├── check_compat.py        # 上游源码静态符号兼容性 1 秒预检
│   └── sync_upstream.py       # 一键拉取上游新 tag + 预检 + 合入
├── maameow_cli/               # 纯 Python 标准库 CLI 客户端与 compat_bridge
├── .github/workflows/
│   └── sync-and-build-cli-apk.yml  # 每日巡检上游发版自动构建 APK 与 CLI
├── docs/
│   ├── ARCHITECTURE.md        # 详细架构与 /api/v1 协议规范
│   └── UPDATE_PLAYBOOK.md     # 上游发版最小改动跟版手册
└── tests/                     # 自动化测试套件
```

---

## 快速上手

### 1. 构建并安装带 CLI 扩展包的 MAA-Meow APK

**方式 A（推荐，免本地装 NDK/JDK25）：GitHub Actions 自动构建**
1. 将本目录推为你的 GitHub 仓库；
2. 在 Actions 中运行 `Sync Upstream MAA-Meow & Build CLI APK`（支持 `debug` 与原版共存，或配置 keystore Secrets 编 `release`）；
3. 下载产物 APK 安装到手机，打开一次 MAA-Meow 即可自动在 `/sdcard/Android/data/<pkg>/files/Maa/cli.json` 生成随机 Bearer Token 并监听 `127.0.0.1:39002`。

**方式 B：本地源码合入编译**
```bash
python scripts/sync_upstream.py --ref v0.30.2 --workdir .tmp-upstream
cd .tmp-upstream
python scripts/setup_maa_core.py --clean
./gradlew assembleDebug -Pmaa.abi=arm64-v8a
```

### 2. 安装 CLI 客户端（手机 Termux 或 PC）

```bash
pip install -e .
# 或者不安装直接运行：
python -m maameow_cli --help
```

### 3. 常用命令速查

```bash
# 手机 Termux 本地直连（自动发现 cli.json 的端口和 Token）
meow doctor
meow status
meow caps
meow caps Fight

# 电脑端经 ADB 控制（自动 adb forward + 读取 Token + 唤醒 App）
meow --transport adb doctor
meow --adb-serial <serial> screenshot -o shot.jpg

# 电脑端经 SSH 隧道或远程 HTTP 控制
meow --ssh-host phone-termux status
meow --url http://192.168.1.20:39002 --token <token> status

# 一键清日常 / 刷图 / 扫描干员与仓库（加 --wait 实时看日志直到完成）
meow run daily --stage 1-7 --times 5 --wait
meow run fight --stage CE-6 --times 3 --medicine 1 --wait
meow run scan --operbox --depot --wait
meow run --profile "日常配置" --wait

# 运行自定义临时任务链（不污染用户配置档，支持所有上游新增字段）
meow run --tasks-json '[{"type":"WakeUp","params":{"clientType":"Bilibili"}},{"type":"Mall","params":{}}]' --wait

# 抄作业（神秘代码或本地 JSON）
meow copilot search --level "12-17"
meow copilot inspect prts://12345
meow copilot run prts://12345 --times 2 --wait
meow copilot run ./my_stage.json --formation --wait

# 原生底层 MaaTaskType 透传（公招计算 / 小游戏 / 生息演算 / 卫戍协议）
meow raw Recruit '{"enable":true,"confirm":[-1],"times":0,"refresh":false}' --wait
meow raw Custom '{"task_names":["..."]}' --wait

# 读取结构化数据 / 日志 / 截图 / Profile / 定时 / 资源更新
meow data operbox --rarity 6
meow data depot --top 20 --export depot.json
meow logs --follow
meow screenshot -o game.jpg
meow profile list
meow schedule list
meow resource check
meow stop --close-game

# 兼容旧版 maa-astrbot 插件（替代旧 maa_bridge.py，监听 127.0.0.1:39001）
meow serve-compat --listen-port 39001
```

所有命令均支持全局 `--json` 开关，直接输出标准 JSON 供 LLM / Agent / 脚本解析。

---

## 相关文档

- 架构设计与完整 HTTP/SSE 协议：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 上游更新最小改动跟版手册：[docs/UPDATE_PLAYBOOK.md](docs/UPDATE_PLAYBOOK.md)
