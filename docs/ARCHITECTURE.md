# MAA-Meow CLI 架构设计

## 1. 设计目标

将 Android 原生 MAA 客户端 [Aliothmoon/MAA-Meow](https://github.com/Aliothmoon/MAA-Meow) 的全部核心能力做成命令行工具（CLI），并满足两项刚性约束：

1. **能力无损**：覆盖普通任务链、自定义临时任务、原生底层 `MaaTaskType` 透传（公招计算、小游戏、生息演算、卫戍协议）、抄作业（`prts://` 神秘代码 / 本地 JSON）、虚拟屏实时截图、实时日志流（SSE）、结构化干员/仓库数据、Profile 管理、定时策略管理、资源检查更新。无需 `force-stop`、无 30 秒倒计时、免 Root（Shizuku 即可）。
2. **上游更新最小改动补上**：上游 `Aliothmoon/MAA-Meow` 迭代频率极高（且 Release 开启 R8 混淆）。架构必须把对上游的耦合压缩到极致，做到绝大多数上游更新 **0 改动自动合入出包**，少数破坏性重构只需修改单一适配文件。

---

## 2. 三层解耦架构

```text
+-----------------------------------------------------------------------+
|  跨端 CLI 客户端 (maameow_cli/, 纯 Python 标准库零依赖)                  |
|  Termux 本地直连 | PC ADB Forward | HTTP/Tailscale | SSH 隧道          |
|  子命令: doctor/status/caps/run/raw/copilot/profile/data/logs/shot... |
|  可选兼容层: meow serve-compat (兼容旧 maa-astrbot HTTP Bridge)         |
+-----------------------------------+-----------------------------------+
                                    | HTTP/1.1 + Bearer Token + SSE + JPEG
                                    v
+-----------------------------------------------------------------------+
|  App 内置极薄 CLI 扩展包 (overlay/.../maameow/cli/)                     |
|                                                                       |
|  [稳定协议层 - 不依赖上游内部 API]                                       |
|    CliServerBootstrap -> CliConfig -> CliHttpServer -> CliRouter      |
|                                               |                       |
|                                         MeowGateway (抽象接口)         |
|                                               |                       |
|  [唯一上游适配层 - 集中全部内部依赖]                                      |
|    MeowAdapter.kt (通过 GlobalContext.get() 取 Koin 单例)              |
|      ├─ TaskTypeInfo.entries + JsonUtils.common (动态发现新任务/字段)   |
|      ├─ StartTaskChainUseCase / MaaCompositionService                  |
|      ├─ CopilotManager / CopilotRepository                             |
|      ├─ TaskChainState / OperBoxRepository / DepotRepository           |
|      ├─ FrameSnapshotter / MaaSessionLogger / TaskChainStatusTracker   |
|      └─ ScheduleStrategyRepository / ScheduleAlarmManager / UpdateSvc  |
+-----------------------------------+-----------------------------------+
                                    | 唯一上游改动：MaaApplication.kt +1 行
                                    v
+-----------------------------------------------------------------------+
|  上游 Aliothmoon/MAA-Meow (原封不动，0 修改 Gradle / Manifest / Proguard)|
+-----------------------------------------------------------------------+
```

---

## 3. 为什么能做到“后续更新最小改动补上”？

### 3.1 对上游原有文件仅改 1 行

| 文件 | 改动量 | 说明 |
| --- | --- | --- |
| `MaaApplication.kt` | **+1 行** | 在 `postCreateApplication()` 末尾调用 `CliServerBootstrap.start(this)` |
| `AndroidManifest.xml` | **0 行** | 复用上游已有的 `INTERNET` 权限，不新增导出组件 |
| `app/build.gradle.kts` | **0 行** | 复用上游自带的 JDK `ServerSocket`、`kotlinx.serialization`、`coroutines`、`Koin`、`Timber` |
| `gradle/libs.versions.toml` | **0 行** | 不引入任何额外第三方依赖 |
| `app/proguard-rules.pro` | **0 行** | 响应全部用 `buildJsonObject` 构造，任务配置复用上游已配置好的 `TaskParamProvider` 序列化器，不受 R8 混淆影响 |
| `koin/AppModule.kt` | **0 行** | `MeowAdapter` 通过 `GlobalContext.get().get<...>()` 惰性获取 Koin Bean |

### 3.2 新增任务与字段自动透出（零枚举）

`MeowAdapter.capabilities()` 动态遍历 `TaskTypeInfo.entries`，用上游自己的 `JsonUtils.common.encodeToJsonElement(TaskParamProvider.serializer(), info.defaultConfig())` 导出每个任务类型的完整字段名、字段类型和默认值。

执行自定义任务链（`POST /api/v1/run`）时：
1. 取目标 `TaskTypeInfo.defaultConfig()` 序列化为 `JsonObject` 模板；
2. 将调用方传入的 `params` 字段合并覆盖；
3. 再由 `JsonUtils.common.decodeFromJsonElement(TaskParamProvider.serializer(), merged)` 反序列化回强类型 `TaskParamProvider`；
4. 直接交给上游 `StartTaskChainUseCase` 执行——既走全套前置检查、资源准备、静音、虚拟屏、遥测，又不写入/污染用户 DataStore Profile。

因此，**只要上游新增了任务类型或给现有配置加了新字段，服务端和 CLI 客户端无需改动任何代码就会自动识别并可用**。

### 3.3 内部 API 重构的单点隔离

所有对 MAA-Meow 内部类的引用全部收口在 `MeowAdapter.kt` 一个文件中，并由 `scripts/check_compat.py` 维护一份**符号依赖清单**。上游发新版后：

1. `scripts/apply_overlay.py` 将新增目录复制进去并按锚点插入 1 行；
2. `scripts/check_compat.py` 不起 Gradle 即可在 1 秒内扫描上游源码树，验证所有依赖的类/方法/参数是否还在；
3. 若全部通过 → 直接交给 GitHub Actions 编译出新版 APK；
4. 若上游重构了某个内部方法签名 → `check_compat.py` 会直接指出是哪个符号变化，只需打开 `MeowAdapter.kt` 调整对应几行。

---

## 4. 安全与配置模型

- 默认仅绑定 `127.0.0.1:39002`，不对外网暴露；
- 配置文件位于外置应用目录 `/sdcard/Android/data/<packageName>/files/Maa/cli.json`（与 MAA 日志同目录，Termux 和 `adb shell` 均可方便读取，且不修改 APK 即可随时改端口/开关/白名单绑定地址）；
- 首次启动自动生成 32 字节强随机 Hex Bearer Token 写入 `cli.json`；
- 除 `/api/v1/health` 仅返回最基本存活信号外，所有接口强制校验 `Authorization: Bearer <token>`（使用常量时间比较）；
- 理智药/源石安全阀：当调用方仅开启 `useMedicine=true` 或 `useStone=true` 但未显式指定数量时，默认限制为 `1`（除非显式传入数量或 `allowDefaultConsumables=true`），避免 Agent / 误操作吃光库存。

---

## 5. HTTP + SSE API 协议（`/api/v1`）

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/api/v1/health` | 存活探测（无需 Token，仅返回版本与协议号） |
| `GET` | `/api/v1/doctor` | 完整环境自检（提权后端状态、已安装客户端、运行模式、资源版本） |
| `GET` | `/api/v1/status` | 执行状态、任务节点进度、虚拟屏 ID、前台/后台包名、最近日志 |
| `GET` | `/api/v1/capabilities` | 动态导出全部 `TaskTypeInfo` 模板 + `MaaTaskType` 列表 |
| `POST` | `/api/v1/run` | 运行已有 Profile 或临时自定义任务链（无 30s 倒计时，不污染 Profile） |
| `POST` | `/api/v1/raw` | 直通底层 `MaaTaskType` + JSON 参数（公招计算/小游戏/生息演算/卫戍协议） |
| `POST` | `/api/v1/stop` | 优雅停止当前任务（可选 `closeGame: true` 关闭虚拟屏） |
| `GET` | `/api/v1/profiles` | 列出所有 Profile 与当前活跃档 |
| `GET` | `/api/v1/profiles/{id}` | 查看指定 Profile 完整任务链 |
| `POST` | `/api/v1/profiles` | 创建 Profile |
| `POST` | `/api/v1/profiles/{id}/switch` | 切换活跃 Profile |
| `PATCH` | `/api/v1/profiles/{id}` | 重命名 Profile 或设置运行时长上限 |
| `DELETE` | `/api/v1/profiles/{id}` | 删除 Profile |
| `GET` | `/api/v1/copilot/search` | 按关键词/关卡搜索 PRTS 作业站 |
| `POST` | `/api/v1/copilot/inspect` | 解析神秘代码（`prts://1234`）或 JSON，返回干员/关卡摘要 |
| `POST` | `/api/v1/copilot/run` | 从神秘代码或原始 JSON 直接落盘并启动抄作业 |
| `GET` | `/api/v1/data/operbox` | 读取结构化干员箱（支持 `profileId`） |
| `GET` | `/api/v1/data/depot` | 读取结构化仓库材料库存（支持 `profileId`） |
| `GET` | `/api/v1/logs` | 读取运行时日志（支持 `tail`、`sinceId`） |
| `GET` | `/api/v1/events` | **SSE 实时事件流**（实时推送状态变化、任务进度、新增日志） |
| `GET` | `/api/v1/screenshot` | 实时抓取虚拟屏当前画面（返回 `image/jpeg`） |
| `GET` | `/api/v1/schedules` | 列出所有定时策略 |
| `POST` | `/api/v1/schedules/{id}/enabled` | 启用/停用定时策略并自动重排闹钟 |
| `GET` | `/api/v1/resource/status` | 查询当前资源版本与更新进度 |
| `POST` | `/api/v1/resource/check` | 检查资源更新 |
| `POST` | `/api/v1/resource/update` | 触发资源下载与应用 |
| `POST` | `/api/v1/game/launch` | 在虚拟屏启动指定游戏客户端 |
| `POST` | `/api/v1/game/close` | 关闭指定游戏客户端 |
| `GET` | `/api/v1/settings` | 查看关键运行设置 |
| `PATCH` | `/api/v1/settings` | 切换运行模式（`BACKGROUND`/`FOREGROUND`）等设置 |
