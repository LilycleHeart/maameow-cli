package com.aliothmoon.maameow.cli

import android.content.Context
import android.view.KeyEvent
import com.aliothmoon.maameow.BuildConfig
import com.aliothmoon.maameow.constant.Packages
import com.aliothmoon.maameow.data.config.MaaPathConfig
import com.aliothmoon.maameow.data.model.CopilotConfig
import com.aliothmoon.maameow.data.model.LogItem
import com.aliothmoon.maameow.data.model.TaskChainNode
import com.aliothmoon.maameow.data.model.TaskParamProvider
import com.aliothmoon.maameow.data.model.TaskProfile
import com.aliothmoon.maameow.data.model.TaskTypeInfo
import com.aliothmoon.maameow.data.model.update.UpdateCheckResult
import com.aliothmoon.maameow.data.model.update.UpdateProcessState
import com.aliothmoon.maameow.data.model.update.UpdateSource
import com.aliothmoon.maameow.data.preferences.AppSettingsManager
import com.aliothmoon.maameow.data.preferences.TaskChainState
import com.aliothmoon.maameow.data.repository.CopilotRepository
import com.aliothmoon.maameow.data.repository.DepotRepository
import com.aliothmoon.maameow.data.repository.DepotSnapshot
import com.aliothmoon.maameow.data.repository.OperBoxRepository
import com.aliothmoon.maameow.data.repository.OperBoxSnapshot
import com.aliothmoon.maameow.data.resource.HotUpdateSync
import com.aliothmoon.maameow.domain.launch.StartTaskChainUseCase
import com.aliothmoon.maameow.domain.models.ClientResourceProfile
import com.aliothmoon.maameow.domain.models.RunMode
import com.aliothmoon.maameow.domain.service.CopilotManager
import com.aliothmoon.maameow.domain.service.FrameSnapshotter
import com.aliothmoon.maameow.domain.service.MaaCompositionService
import com.aliothmoon.maameow.domain.service.MaaResourceLoader
import com.aliothmoon.maameow.domain.service.MaaSessionLogger
import com.aliothmoon.maameow.domain.service.RunLaunchSource
import com.aliothmoon.maameow.domain.service.ScreenPowerController
import com.aliothmoon.maameow.domain.service.WakeUnlockEngine
import com.aliothmoon.maameow.domain.service.resolveStartResultMessage
import com.aliothmoon.maameow.domain.service.update.UpdateService
import com.aliothmoon.maameow.domain.state.isIdle
import com.aliothmoon.maameow.domain.usecase.TaskStartAcknowledgement
import com.aliothmoon.maameow.domain.usecase.TaskStartContext
import com.aliothmoon.maameow.domain.usecase.TaskStartMode
import com.aliothmoon.maameow.maa.callback.TaskChainStatusTracker
import com.aliothmoon.maameow.maa.callback.TaskRunInfo
import com.aliothmoon.maameow.maa.task.MaaTaskParams
import com.aliothmoon.maameow.maa.task.MaaTaskType
import com.aliothmoon.maameow.manager.RemoteServiceManager
import com.aliothmoon.maameow.schedule.data.ScheduleStrategyRepository
import com.aliothmoon.maameow.schedule.model.ScheduleStrategy
import com.aliothmoon.maameow.schedule.service.ScheduleAlarmManager
import com.aliothmoon.maameow.utils.JsonUtils
import com.aliothmoon.maameow.utils.i18n.resolve
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.channelFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import org.koin.core.context.GlobalContext
import java.util.UUID
import kotlin.math.roundToInt

/**
 * 唯一直接引用 MAA-Meow 内部业务类的适配层。
 *
 * 上游若修改内部类或方法签名，只需维护此文件（配合 scripts/check_compat.py 自动检查）。
 * 任务类型与参数字段通过 TaskTypeInfo.entries + TaskParamProvider.serializer() 动态导出，
 * 上游新增任务或字段时无需改动本文件即可自动生效。
 */
internal class MeowAdapter(
    private val context: Context,
) : MeowGateway {

    private val json = JsonUtils.common

    private val appSettings: AppSettingsManager by lazy { GlobalContext.get().get() }
    private val pathConfig: MaaPathConfig by lazy { GlobalContext.get().get() }
    private val taskChainState: TaskChainState by lazy { GlobalContext.get().get() }
    private val compositionService: MaaCompositionService by lazy { GlobalContext.get().get() }
    private val startTaskChainUseCase: StartTaskChainUseCase by lazy { GlobalContext.get().get() }
    private val sessionLogger: MaaSessionLogger by lazy { GlobalContext.get().get() }
    private val statusTracker: TaskChainStatusTracker by lazy { GlobalContext.get().get() }
    private val frameSnapshotter: FrameSnapshotter by lazy { GlobalContext.get().get() }
    private val copilotManager: CopilotManager by lazy { GlobalContext.get().get() }
    private val copilotRepository: CopilotRepository by lazy { GlobalContext.get().get() }
    private val operBoxRepository: OperBoxRepository by lazy { GlobalContext.get().get() }
    private val depotRepository: DepotRepository by lazy { GlobalContext.get().get() }
    private val scheduleRepository: ScheduleStrategyRepository by lazy { GlobalContext.get().get() }
    private val scheduleAlarmManager: ScheduleAlarmManager by lazy { GlobalContext.get().get() }
    private val updateService: UpdateService by lazy { GlobalContext.get().get() }
    private val hotUpdateSync: HotUpdateSync by lazy { GlobalContext.get().get() }
    private val resourceLoader: MaaResourceLoader by lazy { GlobalContext.get().get() }
    private val screenPowerController: ScreenPowerController by lazy { GlobalContext.get().get() }
    private val wakeUnlockEngine: WakeUnlockEngine by lazy { GlobalContext.get().get() }
    private val headlessWakeGuard: CliHeadlessWakeGuard by lazy {
        CliHeadlessWakeGuard(
            context = context,
            appSettingsProvider = { appSettings },
            compositionServiceProvider = { compositionService },
            screenPowerProvider = { screenPowerController },
            wakeUnlockEngineProvider = { wakeUnlockEngine },
        )
    }

    // ---------------------------------------------------------------- 健康与自检

    override fun health(): JsonObject = buildJsonObject {
        put("ok", true)
        put("protocol", "v1")
        put("app", "MAA-Meow")
        put("packageName", BuildConfig.APPLICATION_ID)
        put("versionName", BuildConfig.VERSION_NAME)
        put("versionCode", BuildConfig.VERSION_CODE)
        put("maaCoreVersion", BuildConfig.MAA_CORE_VERSION)
    }

    override suspend fun doctor(): JsonObject {
        awaitTaskChainLoaded()
        val remoteState = RemoteServiceManager.state.value
        val remoteConnected = remoteState is RemoteServiceManager.ServiceState.Connected
        val remoteService = RemoteServiceManager.getInstanceOrNull()
        val installedClients = withContext(Dispatchers.IO) {
            buildJsonObject {
                for ((client, pkg) in Packages) {
                    val installed = runCatching { remoteService?.isPackageInstalled(pkg) }.getOrNull()
                    put(
                        client,
                        buildJsonObject {
                            put("packageName", pkg)
                            if (installed != null) put("installed", installed) else put("installed", JsonNull)
                        },
                    )
                }
            }
        }
        return buildJsonObject {
            put("ok", true)
            put("appVersion", BuildConfig.VERSION_NAME)
            put("appVersionCode", BuildConfig.VERSION_CODE)
            put("maaCoreVersion", BuildConfig.MAA_CORE_VERSION)
            put("resourceVersion", updateService.currentResourceVersion() ?: "")
            put("runMode", appSettings.runMode.value.name)
            put("configuredBackend", appSettings.startupBackend.value.name)
            put("connectedBackend", RemoteServiceManager.connectedBackendOrNull()?.name ?: "")
            put("remoteState", remoteStateName(remoteState))
            put("remoteConnected", remoteConnected)
            put("executionState", compositionService.state.value.name)
            put("activeProfileId", taskChainState.profileId.value)
            put("activeClientType", taskChainState.clientType)
            put("screenInteractive", headlessWakeGuard.isScreenInteractive())
            put("keyguardLocked", headlessWakeGuard.isKeyguardLocked())
            put("headlessWakeManaged", headlessWakeGuard.isManaged())
            put("rootKeepAlive", headlessWakeGuard.isRootKeepAliveRunning())
            put("refreshRate60Active", headlessWakeGuard.isRefreshRate60Active())
            put("rootDir", pathConfig.rootDir)
            put("installedClients", installedClients)
        }
    }

    override suspend fun status(): JsonObject {
        awaitTaskChainLoaded()
        val execState = compositionService.state.value
        val activeId = taskChainState.profileId.value
        val activeProfile = taskChainState.profiles.value.find { it.id == activeId }
        val tasks = statusTracker.tasks.value
        val recentLogs = sessionLogger.logs.value.takeLast(10)
        val remoteState = RemoteServiceManager.state.value

        return buildJsonObject {
            put("ok", true)
            put("state", execState.name)
            put("running", !execState.isIdle)
            put("runMode", appSettings.runMode.value.name)
            put("remoteState", remoteStateName(remoteState))
            put("connectedBackend", RemoteServiceManager.connectedBackendOrNull()?.name ?: "")
            put("screenInteractive", headlessWakeGuard.isScreenInteractive())
            put("keyguardLocked", headlessWakeGuard.isKeyguardLocked())
            put("headlessWakeManaged", headlessWakeGuard.isManaged())
            put("rootKeepAlive", headlessWakeGuard.isRootKeepAliveRunning())
            put("refreshRate60Active", headlessWakeGuard.isRefreshRate60Active())
            put("backgroundDisplayId", compositionService.backgroundDisplayId.value)
            put("backgroundDisplayPackage", compositionService.backgroundDisplayPackage.value ?: "")
            put("activeProfileId", activeId)
            put("activeProfileName", activeProfile?.name ?: "")
            put("clientType", taskChainState.clientType)
            put("tasks", buildJsonArray { tasks.forEach { add(encodeTaskRunInfo(it)) } })
            put("recentLogs", buildJsonArray { recentLogs.forEach { add(encodeLogItem(it)) } })
        }
    }

    // ---------------------------------------------------------------- 动态能力发现（零枚举）

    override suspend fun capabilities(): JsonObject {
        val taskTypes = buildJsonArray {
            for (info in TaskTypeInfo.entries) {
                val defaultCfg = info.defaultConfig()
                val rawObj = json.encodeToJsonElement(TaskParamProvider.serializer(), defaultCfg).jsonObject
                val fullType = rawObj["type"]?.jsonPrimitive?.contentOrNull.orEmpty()
                val shortName = shortTypeName(fullType)
                val fields = buildJsonObject {
                    for ((k, v) in rawObj) {
                        if (k == "type") continue
                        put(
                            k,
                            buildJsonObject {
                                put("type", jsonValueType(v))
                                put("default", v)
                            },
                        )
                    }
                }
                add(
                    buildJsonObject {
                        put("enum", info.name)
                        put("type", shortName)
                        put("fullType", fullType)
                        put("displayName", info.defaultName(context))
                        put("inDefaultChain", info.inDefaultChain)
                        put("enabledByDefault", info.enabledByDefault)
                        put("fields", fields)
                    },
                )
            }
        }
        val rawTaskTypes = buildJsonArray {
            for (t in MaaTaskType.entries) {
                add(
                    buildJsonObject {
                        put("enum", t.name)
                        put("value", t.value)
                    },
                )
            }
        }
        val clients = buildJsonArray {
            for ((name, pkg) in Packages) {
                add(
                    buildJsonObject {
                        put("clientType", name)
                        put("packageName", pkg)
                    },
                )
            }
        }
        return buildJsonObject {
            put("ok", true)
            put("protocol", "v1")
            put("taskTypes", taskTypes)
            put("rawTaskTypes", rawTaskTypes)
            put("clients", clients)
        }
    }

    // ---------------------------------------------------------------- 任务执行

    override suspend fun run(body: JsonObject): JsonObject {
        awaitTaskChainLoaded()
        val force = body["force"]?.jsonPrimitive?.booleanOrNull ?: false
        if (!compositionService.state.value.isIdle) {
            if (force) {
                compositionService.stop(MaaCompositionService.StopOrigin.PREEMPTED)
            } else {
                return fail("already_running", "当前已有任务在运行，可先停止或传入 force=true")
            }
        }

        val profileSelector = body["profileId"]?.jsonPrimitive?.contentOrNull
            ?: body["profile"]?.jsonPrimitive?.contentOrNull
        val tasksEl = body["tasks"] as? JsonArray
        val clientOverride = body["clientType"]?.jsonPrimitive?.contentOrNull
            ?: body["client"]?.jsonPrimitive?.contentOrNull
        val autoAck = body["autoAck"]?.jsonPrimitive?.booleanOrNull ?: true
        val allowDefaultConsumables = body["allowDefaultConsumables"]?.jsonPrimitive?.booleanOrNull ?: false
        val fromNodeId = body["fromNodeId"]?.jsonPrimitive?.contentOrNull
        val label = body["label"]?.jsonPrimitive?.contentOrNull

        val targetChain: List<TaskChainNode>
        val durationLimit: Int?
        val profileIdForRun: String?
        val warnings = mutableListOf<String>()

        if (tasksEl != null) {
            if (tasksEl.isEmpty()) {
                return fail("invalid_argument", "tasks 数组不能为空")
            }
            val built = buildAdhocChain(
                tasksArray = tasksEl,
                clientOverride = clientOverride,
                allowDefaultConsumables = allowDefaultConsumables,
                warnings = warnings,
            )
            targetChain = built
            durationLimit = body["runDurationLimitMinutes"]?.jsonPrimitive?.intOrNull
            profileIdForRun = taskChainState.profileId.value.takeIf { it.isNotEmpty() }
        } else {
            val profile = if (!profileSelector.isNullOrBlank()) {
                resolveProfile(profileSelector)
                    ?: return fail("not_found", "未找到配置档: $profileSelector")
            } else {
                val activeId = taskChainState.profileId.value
                taskChainState.profiles.value.find { it.id == activeId }
                    ?: return fail("not_found", "当前无活跃配置档")
            }
            targetChain = profile.chain
            durationLimit = profile.runDurationLimitMinutes
            profileIdForRun = profile.id
        }

        val acks = if (autoAck) TaskStartAcknowledgement.entries.toSet() else emptySet()
        val startCtx = TaskStartContext(
            mode = TaskStartMode.MANUAL,
            acknowledgements = acks,
            fromNodeId = fromNodeId,
            profileId = profileIdForRun,
            launchSource = RunLaunchSource.EXTERNAL,
        )

        val wakeInfo = headlessWakeGuard.ensureInteractiveForTask()
        val result = startTaskChainUseCase(
            chain = targetChain,
            profileRunDurationLimitMinutes = durationLimit,
            context = startCtx,
            scheduleLabel = label,
        )

        return when (result) {
            is StartTaskChainUseCase.Result.Success -> buildJsonObject {
                put("ok", true)
                put("started", true)
                put("mode", if (tasksEl != null) "adhoc" else "profile")
                put("profileId", profileIdForRun ?: "")
                put("taskCount", targetChain.count { it.enabled })
                put("tasks", buildJsonArray {
                    targetChain.filter { it.enabled }.forEach { add(JsonPrimitive(it.name)) }
                })
                put("headlessWake", wakeInfo)
                put("warnings", buildJsonArray { warnings.forEach { add(JsonPrimitive(it)) } })
            }

            is StartTaskChainUseCase.Result.SuccessWithoutCore -> {
                headlessWakeGuard.onTaskStartFailed()
                buildJsonObject {
                    put("ok", true)
                    put("started", false)
                    put("sideTaskOnly", true)
                    put("message", result.message?.resolve(context) ?: "旁路任务执行完成")
                    put("headlessWake", wakeInfo)
                    put("warnings", buildJsonArray { warnings.forEach { add(JsonPrimitive(it)) } })
                }
            }

            is StartTaskChainUseCase.Result.Failed -> {
                headlessWakeGuard.onTaskStartFailed()
                buildJsonObject {
                    put("ok", false)
                    put("code", result.executionResult.name.lowercase())
                    put("error", result.message.resolve(context))
                    put("headlessWake", wakeInfo)
                    put("warnings", buildJsonArray { warnings.forEach { add(JsonPrimitive(it)) } })
                }
            }
        }
    }

    override suspend fun runRaw(body: JsonObject): JsonObject {
        awaitTaskChainLoaded()
        val force = body["force"]?.jsonPrimitive?.booleanOrNull ?: false
        if (!compositionService.state.value.isIdle) {
            if (force) {
                compositionService.stop(MaaCompositionService.StopOrigin.PREEMPTED)
            } else {
                return fail("already_running", "当前已有任务在运行，可先停止或传入 force=true")
            }
        }

        val tasksArray = when {
            body["tasks"] is JsonArray -> body["tasks"]!!.jsonArray
            body["type"] != null -> buildJsonArray { add(body) }
            else -> return fail("invalid_argument", "需要提供 type+params 或 tasks 数组")
        }
        if (tasksArray.isEmpty()) {
            return fail("invalid_argument", "raw tasks 不能为空")
        }

        val maaTasks = mutableListOf<MaaTaskParams>()
        for (item in tasksArray) {
            val obj = item.jsonObject
            val rawType = obj["type"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
            val taskType = resolveMaaTaskType(rawType)
                ?: return fail(
                    "invalid_argument",
                    "未知 MaaTaskType: $rawType，可选: ${MaaTaskType.entries.joinToString { it.value }}",
                )
            val paramsEl = obj["params"]
            val paramsStr = when (paramsEl) {
                null, JsonNull -> "{}"
                is JsonPrimitive -> if (paramsEl.isString) paramsEl.content else paramsEl.toString()
                else -> paramsEl.toString()
            }
            maaTasks += MaaTaskParams(type = taskType, params = paramsStr)
        }

        val clientType = normalizeClientType(
            body["clientType"]?.jsonPrimitive?.contentOrNull
                ?: body["client"]?.jsonPrimitive?.contentOrNull
                ?: taskChainState.clientType,
        )

        val wakeInfo = headlessWakeGuard.ensureInteractiveForTask()
        compositionService.prepareResources(clientType, awaitHotUpdate = false)
        val startResult = compositionService.startCopilot(maaTasks, clientType)
        if (startResult !is MaaCompositionService.StartResult.Success) {
            headlessWakeGuard.onTaskStartFailed()
        }
        val baseResp = encodeStartResult(startResult, clientType, maaTasks.map { it.type.value })
        return buildJsonObject {
            for ((k, v) in baseResp) put(k, v)
            put("headlessWake", wakeInfo)
        }
    }

    override suspend fun stop(closeGame: Boolean): JsonObject {
        val stopResult = compositionService.stop(MaaCompositionService.StopOrigin.USER)
        if (closeGame) {
            compositionService.stopVirtualDisplay()
        }
        headlessWakeGuard.onStopRequested()
        return buildJsonObject {
            put("ok", stopResult is MaaCompositionService.StopResult.Success)
            put("result", if (stopResult is MaaCompositionService.StopResult.Success) "STOPPED" else "STOP_FAILED")
            put("closeGame", closeGame)
        }
    }

    // ---------------------------------------------------------------- Profile 管理

    override suspend fun listProfiles(): JsonObject {
        awaitTaskChainLoaded()
        val activeId = taskChainState.profileId.value
        val profiles = taskChainState.profiles.value
        return buildJsonObject {
            put("ok", true)
            put("activeProfileId", activeId)
            put("profiles", buildJsonArray {
                profiles.forEach { p -> add(encodeProfileSummary(p, p.id == activeId)) }
            })
        }
    }

    override suspend fun getProfile(idOrName: String): JsonObject? {
        awaitTaskChainLoaded()
        val profile = resolveProfile(idOrName) ?: return null
        val activeId = taskChainState.profileId.value
        return buildJsonObject {
            put("ok", true)
            put("profile", encodeProfileDetail(profile, profile.id == activeId))
        }
    }

    override suspend fun createProfile(name: String?): JsonObject {
        awaitTaskChainLoaded()
        val newId = taskChainState.createProfile()
        if (!name.isNullOrBlank()) {
            taskChainState.renameProfile(newId, name)
        }
        val created = taskChainState.profiles.value.find { it.id == newId }
        return buildJsonObject {
            put("ok", true)
            put("id", newId)
            put("name", created?.name ?: (name ?: ""))
        }
    }

    override suspend fun switchProfile(idOrName: String): JsonObject {
        awaitTaskChainLoaded()
        val target = resolveProfile(idOrName)
            ?: return fail("not_found", "未找到配置档: $idOrName")
        taskChainState.switchProfile(target.id)
        return buildJsonObject {
            put("ok", true)
            put("activeProfileId", target.id)
            put("name", target.name)
        }
    }

    override suspend fun updateProfile(idOrName: String, body: JsonObject): JsonObject {
        awaitTaskChainLoaded()
        val target = resolveProfile(idOrName)
            ?: return fail("not_found", "未找到配置档: $idOrName")
        body["name"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() }?.let {
            taskChainState.renameProfile(target.id, it)
        }
        if ("runDurationLimitMinutes" in body) {
            val minutes = body["runDurationLimitMinutes"]?.jsonPrimitive?.intOrNull
            taskChainState.setProfileRunDurationLimit(target.id, minutes)
        }
        val updated = taskChainState.profiles.value.find { it.id == target.id } ?: target
        return buildJsonObject {
            put("ok", true)
            put("profile", encodeProfileSummary(updated, updated.id == taskChainState.profileId.value))
        }
    }

    override suspend fun deleteProfile(idOrName: String): JsonObject {
        awaitTaskChainLoaded()
        val target = resolveProfile(idOrName)
            ?: return fail("not_found", "未找到配置档: $idOrName")
        if (taskChainState.profiles.value.size <= 1) {
            return fail("conflict", "不能删除最后一个配置档")
        }
        taskChainState.removeProfile(target.id)
        return buildJsonObject {
            put("ok", true)
            put("deletedId", target.id)
            put("activeProfileId", taskChainState.profileId.value)
        }
    }

    // ---------------------------------------------------------------- 抄作业 Copilot

    override suspend fun searchCopilot(query: Map<String, String>): JsonObject {
        val params = LinkedHashMap<String, String>()
        params["page"] = query["page"] ?: "1"
        params["limit"] = query["limit"] ?: "15"
        query["keyword"]?.takeIf { it.isNotBlank() }?.let { params["document"] = it }
        query["level"]?.takeIf { it.isNotBlank() }?.let { params["level_keyword"] = it }
        query["operator"]?.takeIf { it.isNotBlank() }?.let { params["operator"] = it }
        query["orderBy"]?.takeIf { it.isNotBlank() }?.let { params["order_by"] = it }

        val result = copilotManager.searchCopilots(params)
        val page = result.getOrElse {
            return fail("network_error", it.message ?: "搜索作业失败")
        }
        return buildJsonObject {
            put("ok", true)
            put("page", page.page)
            put("total", page.total)
            put("hasNext", page.hasNext)
            put("items", buildJsonArray {
                page.data.forEach { item ->
                    val parsed = copilotManager.parseJson(item.content).getOrNull()
                    add(
                        buildJsonObject {
                            put("id", item.id)
                            put("code", "prts://${item.id}")
                            put("uploader", item.uploader)
                            put("views", item.views)
                            put("like", item.like)
                            put("stageName", parsed?.stageName ?: "")
                            put("title", parsed?.doc?.title ?: "")
                        },
                    )
                }
            })
        }
    }

    override suspend fun inspectCopilot(body: JsonObject): JsonObject {
        val code = body["code"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        val rawJson = body["json"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()

        val (copilotId, taskData) = when {
            code.isNotEmpty() -> {
                val parsed = copilotManager.parseFromId(code).getOrElse {
                    return fail("copilot_error", it.message ?: "解析神秘代码失败")
                }
                parsed.first to parsed.second
            }

            rawJson.isNotEmpty() -> {
                val parsed = copilotManager.parseJson(rawJson).getOrElse {
                    return fail("copilot_error", it.message ?: "解析作业 JSON 失败")
                }
                null to parsed
            }

            else -> return fail("invalid_argument", "需要提供 code (如 prts://1234) 或 json")
        }

        val summary = copilotManager.getOperatorSummary(taskData)
        return buildJsonObject {
            put("ok", true)
            if (copilotId != null) {
                put("id", copilotId)
                put("code", "prts://$copilotId")
            }
            put("type", taskData.type)
            put("stageName", taskData.stageName)
            put("title", taskData.doc.title)
            put("details", taskData.doc.details)
            put("minimumRequired", taskData.minimumRequired)
            put("difficulty", taskData.difficulty)
            put("operatorCount", summary.totalCount)
            put("operators", buildJsonArray {
                summary.operators.forEach { op ->
                    add(
                        buildJsonObject {
                            put("name", op.name)
                            put("skill", op.skill)
                            op.promotion?.let {
                                put("elite", it.elite)
                                put("level", it.level)
                            }
                        },
                    )
                }
            })
            put("groups", buildJsonArray {
                summary.groups.forEach { (groupName, opers) ->
                    add(
                        buildJsonObject {
                            put("name", groupName)
                            put("operators", buildJsonArray { opers.forEach { add(JsonPrimitive(it.name)) } })
                        },
                    )
                }
            })
        }
    }

    override suspend fun runCopilot(body: JsonObject): JsonObject {
        awaitTaskChainLoaded()
        val force = body["force"]?.jsonPrimitive?.booleanOrNull ?: false
        if (!compositionService.state.value.isIdle) {
            if (force) {
                compositionService.stop(MaaCompositionService.StopOrigin.PREEMPTED)
            } else {
                return fail("already_running", "当前已有任务在运行，可先停止或传入 force=true")
            }
        }

        val code = body["code"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        val rawJsonInput = body["json"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        val fileName = body["fileName"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
            .ifEmpty { "cli_copilot_${System.currentTimeMillis()}.json" }

        val (savedPath, taskData) = when {
            code.isNotEmpty() -> {
                val (id, data, content) = copilotManager.parseFromId(code).getOrElse {
                    return fail("copilot_error", it.message ?: "下载神秘代码作业失败")
                }
                val path = copilotRepository.saveCopilotJson(id, content)
                path to data
            }

            rawJsonInput.isNotEmpty() -> {
                val data = copilotManager.parseJson(rawJsonInput).getOrElse {
                    return fail("copilot_error", it.message ?: "作业 JSON 语法或结构错误")
                }
                val path = copilotRepository.saveCopilotJsonByName(fileName, rawJsonInput)
                path to data
            }

            else -> return fail("invalid_argument", "需要提供 code (如 prts://1234) 或 json")
        }

        val explicitTaskType = body["taskType"]?.jsonPrimitive?.contentOrNull?.trim()
        val taskType = when {
            !explicitTaskType.isNullOrEmpty() -> resolveMaaTaskType(explicitTaskType)
                ?: return fail("invalid_argument", "无效 taskType: $explicitTaskType")

            taskData.type.equals("SSS", ignoreCase = true) || taskData.stages.isNotEmpty() ->
                MaaTaskType.SSS_COPILOT

            else -> MaaTaskType.COPILOT
        }

        val baseConfig = copilotRepository.loadConfig() ?: CopilotConfig()
        val loopTimes = body["loopTimes"]?.jsonPrimitive?.intOrNull ?: baseConfig.loopTimes
        val config = baseConfig.copy(
            formation = body["formation"]?.jsonPrimitive?.booleanOrNull ?: baseConfig.formation,
            addTrust = body["addTrust"]?.jsonPrimitive?.booleanOrNull ?: baseConfig.addTrust,
            ignoreRequirements = body["ignoreRequirements"]?.jsonPrimitive?.booleanOrNull
                ?: baseConfig.ignoreRequirements,
            useSanityPotion = body["useSanityPotion"]?.jsonPrimitive?.booleanOrNull
                ?: baseConfig.useSanityPotion,
            useSupportUnit = body["useSupportUnit"]?.jsonPrimitive?.booleanOrNull
                ?: baseConfig.useSupportUnit,
            supportUnitUsage = body["supportUnitUsage"]?.jsonPrimitive?.intOrNull
                ?: baseConfig.supportUnitUsage,
            loop = body["loop"]?.jsonPrimitive?.booleanOrNull ?: (loopTimes > 1),
            loopTimes = loopTimes.coerceAtLeast(1),
            useFormation = body["useFormation"]?.jsonPrimitive?.booleanOrNull ?: baseConfig.useFormation,
            formationIndex = body["formationIndex"]?.jsonPrimitive?.intOrNull ?: baseConfig.formationIndex,
        )

        val clientType = normalizeClientType(
            body["clientType"]?.jsonPrimitive?.contentOrNull
                ?: body["client"]?.jsonPrimitive?.contentOrNull
                ?: taskChainState.clientType,
        )

        val wakeInfo = headlessWakeGuard.ensureInteractiveForTask()
        val taskParams = copilotManager.buildSingleTask(
            taskType = taskType,
            filePath = savedPath,
            config = config,
        )
        compositionService.prepareResources(clientType, awaitHotUpdate = false)
        val startResult = compositionService.startCopilot(listOf(taskParams), clientType)
        if (startResult !is MaaCompositionService.StartResult.Success) {
            headlessWakeGuard.onTaskStartFailed()
        }
        val baseResp = encodeStartResult(startResult, clientType, listOf(taskType.value))
        return buildJsonObject {
            for ((k, v) in baseResp) put(k, v)
            put("headlessWake", wakeInfo)
            put("stageName", taskData.stageName)
            put("title", taskData.doc.title)
            put("savedPath", savedPath)
        }
    }

    // ---------------------------------------------------------------- 结构化识别数据

    override suspend fun getOperBox(profileId: String?): JsonObject {
        withTimeoutOrNull(5_000L) { operBoxRepository.isLoaded.first { it } }
        val snap = operBoxRepository.snapshotOf(profileId)
        val elem = json.encodeToJsonElement(OperBoxSnapshot.serializer(), snap)
        return buildJsonObject {
            put("ok", true)
            put("profileId", profileId ?: taskChainState.profileId.value)
            put("hasSynced", snap.hasSynced)
            put("ownedCount", snap.owned.size)
            put("notOwnedCount", snap.notOwned.size)
            put("data", elem)
        }
    }

    override suspend fun getDepot(profileId: String?): JsonObject {
        withTimeoutOrNull(5_000L) { depotRepository.isLoaded.first { it } }
        val snap = depotRepository.snapshotOf(profileId)
        val elem = json.encodeToJsonElement(DepotSnapshot.serializer(), snap)
        return buildJsonObject {
            put("ok", true)
            put("profileId", profileId ?: taskChainState.profileId.value)
            put("hasSynced", snap.hasSynced)
            put("itemCount", snap.items.size)
            put("data", elem)
        }
    }

    // ---------------------------------------------------------------- 日志、SSE 与截图

    override suspend fun getLogs(tail: Int, sinceId: Long?): JsonObject {
        val all = sessionLogger.logs.value
        val filtered = if (sinceId != null) {
            all.filter { it.id > sinceId }
        } else {
            all.takeLast(tail)
        }
        return buildJsonObject {
            put("ok", true)
            put("state", compositionService.state.value.name)
            put("lastId", all.lastOrNull()?.id ?: 0L)
            put("logs", buildJsonArray { filtered.forEach { add(encodeLogItem(it)) } })
        }
    }

    override fun streamEvents(sinceLogId: Long?): Flow<CliSseEvent> = channelFlow {
        val initialLogs = sessionLogger.logs.value
        var lastSentLogId = sinceLogId ?: (initialLogs.lastOrNull()?.id ?: 0L)

        // 先推送一份初始快照，方便 --wait 客户端同步初始状态
        send(
            CliSseEvent(
                event = "snapshot",
                data = buildJsonObject {
                    put("state", compositionService.state.value.name)
                    put("running", !compositionService.state.value.isIdle)
                    put("lastLogId", lastSentLogId)
                    put("tasks", buildJsonArray {
                        statusTracker.tasks.value.forEach { add(encodeTaskRunInfo(it)) }
                    })
                },
            ),
        )

        if (sinceLogId != null) {
            for (item in initialLogs) {
                if (item.id > sinceLogId) {
                    send(CliSseEvent(event = "log", id = item.id.toString(), data = encodeLogItem(item)))
                    lastSentLogId = item.id
                }
            }
        }

        launch {
            var prev = compositionService.state.value
            compositionService.state.collect { cur ->
                if (cur != prev) {
                    prev = cur
                    send(
                        CliSseEvent(
                            event = "state",
                            data = buildJsonObject {
                                put("state", cur.name)
                                put("running", !cur.isIdle)
                                put("timestampMillis", System.currentTimeMillis())
                            },
                        ),
                    )
                }
            }
        }

        launch {
            statusTracker.tasks.collect { tasks ->
                send(
                    CliSseEvent(
                        event = "tasks",
                        data = buildJsonObject {
                            put("tasks", buildJsonArray { tasks.forEach { add(encodeTaskRunInfo(it)) } })
                        },
                    ),
                )
            }
        }

        launch {
            sessionLogger.logs.collect { list ->
                for (item in list) {
                    if (item.id > lastSentLogId) {
                        lastSentLogId = item.id
                        send(CliSseEvent(event = "log", id = item.id.toString(), data = encodeLogItem(item)))
                    }
                }
            }
        }
    }

    override suspend fun captureScreenshotJpeg(): ByteArray? = withContext(Dispatchers.IO) {
        frameSnapshotter.captureJpeg()
    }

    // ---------------------------------------------------------------- 定时策略

    override suspend fun listSchedules(): JsonObject {
        withTimeoutOrNull(5_000L) { scheduleRepository.isLoaded.first { it } }
        val strategies = scheduleRepository.strategies.value
        return buildJsonObject {
            put("ok", true)
            put("schedules", buildJsonArray {
                strategies.forEach { s -> add(encodeSchedule(s)) }
            })
        }
    }

    override suspend fun setScheduleEnabled(id: String, enabled: Boolean): JsonObject {
        withTimeoutOrNull(5_000L) { scheduleRepository.isLoaded.first { it } }
        val exists = scheduleRepository.getAll().any { it.id == id }
        if (!exists) return fail("not_found", "未找到定时策略: $id")
        scheduleRepository.setEnabled(id, enabled)
        scheduleAlarmManager.rescheduleAll(scheduleRepository.getAll())
        return buildJsonObject {
            put("ok", true)
            put("id", id)
            put("enabled", enabled)
        }
    }

    // ---------------------------------------------------------------- 资源版本与更新

    override suspend fun resourceStatus(): JsonObject {
        val state = updateService.resourceProcessState.value
        return buildJsonObject {
            put("ok", true)
            put("currentVersion", updateService.currentResourceVersion() ?: "")
            put("updateSource", appSettings.updateSource.value.name)
            put("process", encodeUpdateProcessState(state))
        }
    }

    override suspend fun checkResourceUpdate(): JsonObject {
        val current = updateService.currentResourceVersion().orEmpty()
        val result = updateService.checkResourceUpdate(current)
        return when (result) {
            is UpdateCheckResult.Available -> buildJsonObject {
                put("ok", true)
                put("available", true)
                put("currentVersion", current)
                put("latestVersion", result.info.version)
                put("releaseNote", result.info.releaseNote ?: "")
            }

            is UpdateCheckResult.UpToDate -> buildJsonObject {
                put("ok", true)
                put("available", false)
                put("currentVersion", result.version)
            }

            is UpdateCheckResult.Error -> buildJsonObject {
                put("ok", false)
                put("code", "update_check_failed")
                put("currentVersion", current)
                put("error", result.error.text.resolve(context))
            }
        }
    }

    override suspend fun downloadResourceUpdate(sourceName: String?): JsonObject {
        val source = if (sourceName.isNullOrBlank()) {
            appSettings.updateSource.value
        } else {
            UpdateSource.entries.find { it.name.equals(sourceName.trim(), ignoreCase = true) }
                ?: return fail(
                    "invalid_argument",
                    "无效更新源: $sourceName，可选: ${UpdateSource.entries.joinToString { it.name }}",
                )
        }
        val current = updateService.currentResourceVersion().orEmpty()
        val result = updateService.downloadResource(
            source = source,
            currentVersion = current,
            target = pathConfig.overlayPackFile,
        )
        return result.fold(
            onSuccess = {
                buildJsonObject {
                    put("ok", true)
                    put("source", source.name)
                    put("currentVersion", updateService.currentResourceVersion() ?: "")
                    put("process", encodeUpdateProcessState(updateService.resourceProcessState.value))
                }
            },
            onFailure = {
                fail("update_failed", it.message ?: "资源更新失败")
            },
        )
    }

    override suspend fun hotUpdateResources(clientType: String?): JsonObject {
        awaitTaskChainLoaded()
        val resolved = normalizeClientType(clientType ?: taskChainState.clientType)
        val metaClient = ClientResourceProfile.metadataClient(resolved)
        val finished = withTimeoutOrNull(25_000L) {
            hotUpdateSync.refreshAsync(metaClient).await()
            true
        } ?: false
        val stageActRaw = hotUpdateSync.stageActivity()
        val stageActEl: JsonElement = if (!stageActRaw.isNullOrBlank()) {
            runCatching { json.parseToJsonElement(stageActRaw) }.getOrDefault(JsonNull)
        } else {
            JsonNull
        }
        return buildJsonObject {
            put("ok", true)
            put("clientType", resolved)
            put("metadataClient", metaClient)
            put("completed", finished)
            put("revision", hotUpdateSync.revision.value)
            put("coreRevision", hotUpdateSync.coreRevision.value)
            put("stageActivity", stageActEl)
        }
    }

    // ---------------------------------------------------------------- 任务覆写与原生导航模板

    override suspend fun getTaskOverrides(): JsonObject = withContext(Dispatchers.IO) {
        runCatching { pathConfig.ensureOverridesTemplate() }
        val file = pathConfig.overrideTasksFile
        val rawText = if (file.isFile) runCatching { file.readText() }.getOrDefault("{}") else "{}"
        val parsed = runCatching { json.parseToJsonElement(rawText).jsonObject }.getOrDefault(JsonObject(emptyMap()))
        buildJsonObject {
            put("ok", true)
            put("enabled", appSettings.tasksOverrideEnabled.value)
            put("path", file.absolutePath)
            put("keyCount", parsed.size)
            put("tasks", parsed)
        }
    }

    override suspend fun updateTaskOverrides(body: JsonObject): JsonObject = withContext(Dispatchers.IO) {
        val mode = body["mode"]?.jsonPrimitive?.contentOrNull?.trim()?.lowercase() ?: "merge"
        val enabled = body["enabled"]?.jsonPrimitive?.booleanOrNull ?: true
        val incomingTasks = body["tasks"] as? JsonObject
        val deleteKeys = (body["deleteKeys"] as? JsonArray)
            ?.mapNotNull { it.jsonPrimitive.contentOrNull }
            ?.toSet()
            .orEmpty()

        runCatching { pathConfig.ensureOverridesTemplate() }
        val file = pathConfig.overrideTasksFile
        val existing = if (file.isFile) {
            runCatching { json.parseToJsonElement(file.readText()).jsonObject }.getOrDefault(JsonObject(emptyMap()))
        } else {
            JsonObject(emptyMap())
        }

        val nextMap = LinkedHashMap<String, JsonElement>()
        if (mode == "replace") {
            if (incomingTasks != null) {
                nextMap.putAll(incomingTasks)
            }
        } else {
            nextMap.putAll(existing)
            if (incomingTasks != null) {
                nextMap.putAll(incomingTasks)
            }
        }
        for (dk in deleteKeys) {
            nextMap.remove(dk)
        }

        val nextObj = JsonObject(nextMap)
        val encoded = json.encodeToString(JsonObject.serializer(), nextObj)
        file.parentFile?.mkdirs()
        val tmp = java.io.File(file.parentFile, ".${file.name}.tmp")
        tmp.writeText(encoded)
        if (!tmp.renameTo(file)) {
            file.writeText(encoded)
            tmp.delete()
        }

        appSettings.setTasksOverrideEnabled(enabled)
        resourceLoader.invalidate()

        buildJsonObject {
            put("ok", true)
            put("mode", mode)
            put("enabled", enabled)
            put("path", file.absolutePath)
            put("keyCount", nextObj.size)
            put("keys", buildJsonArray { nextObj.keys.forEach { add(JsonPrimitive(it)) } })
            put("invalidated", true)
        }
    }

    // ---------------------------------------------------------------- 后台虚拟屏原生触控（息屏可用）

    override suspend fun dispatchInput(body: JsonObject): JsonObject {
        val remote = RemoteServiceManager.getInstanceOrNull()
            ?: return fail("service_unavailable", "提权服务未连接，无法向后台虚拟屏注入事件")
        val action = body["action"]?.jsonPrimitive?.contentOrNull?.trim()?.lowercase() ?: "tap"
        val normalized = body["normalized"]?.jsonPrimitive?.booleanOrNull ?: false
        val screenW = body["screenW"]?.jsonPrimitive?.intOrNull?.takeIf { it > 0 } ?: 1280
        val screenH = body["screenH"]?.jsonPrimitive?.intOrNull?.takeIf { it > 0 } ?: 720

        fun coord(field: String, limit: Int): Int {
            val raw = body[field]?.jsonPrimitive?.doubleOrNull
                ?: throw IllegalArgumentException("缺少坐标参数: $field")
            val scaled = if (normalized) raw / 1000.0 * limit else raw
            return scaled.roundToInt().coerceIn(0, limit - 1)
        }

        val wakeInfo = headlessWakeGuard.ensureInteractiveForInput()
        val displayId = withContext(Dispatchers.IO) {
            val cur = compositionService.backgroundDisplayId.value
            if (cur > 0) {
                // 调用 startVirtualDisplay 走原生 PowerController.ensureDisplayAwake 唤醒独立电源组
                runCatching { remote.startVirtualDisplay() }.getOrDefault(cur)
            } else {
                runCatching { remote.startVirtualDisplay() }.getOrDefault(-1)
            }
        }
        if (displayId <= 0) {
            return fail("service_unavailable", "后台虚拟屏未就绪（displayId=$displayId）")
        }

        val wasIdle = compositionService.state.value.isIdle
        if (wasIdle) {
            withContext(Dispatchers.IO) { runCatching { remote.setUserActivityKeepAlive(true) } }
        }
        try {
            return when (action) {
                "tap" -> {
                    val px = coord("x", screenW)
                    val py = coord("y", screenH)
                    val holdMs = (body["holdMs"]?.jsonPrimitive?.intOrNull ?: 60).coerceIn(20, 1500).toLong()
                    withContext(Dispatchers.IO) { remote.touchDown(px, py, 0) }
                    delay(holdMs)
                    withContext(Dispatchers.IO) { remote.touchUp(px, py, 0) }
                    buildJsonObject {
                        put("ok", true)
                        put("backend", "remote_service_native")
                        put("action", "tap")
                        put("displayId", displayId)
                        put("x", px)
                        put("y", py)
                        put("headlessWake", wakeInfo)
                    }
                }

                "swipe" -> {
                    val x1 = coord("x", screenW)
                    val y1 = coord("y", screenH)
                    val x2 = coord("x2", screenW)
                    val y2 = coord("y2", screenH)
                    val durationMs = (body["durationMs"]?.jsonPrimitive?.intOrNull
                        ?: body["duration"]?.jsonPrimitive?.intOrNull
                        ?: 350).coerceIn(80, 3000)
                    val steps = (durationMs / 25).coerceIn(6, 25)
                    val stepDelay = (durationMs / steps).coerceAtLeast(10).toLong()
                    withContext(Dispatchers.IO) { remote.touchDown(x1, y1, 0) }
                    for (i in 1..steps) {
                        val t = i.toDouble() / steps.toDouble()
                        val cx = (x1 + (x2 - x1) * t).roundToInt().coerceIn(0, screenW - 1)
                        val cy = (y1 + (y2 - y1) * t).roundToInt().coerceIn(0, screenH - 1)
                        delay(stepDelay)
                        withContext(Dispatchers.IO) { remote.touchMove(cx, cy, 0) }
                    }
                    delay(30L)
                    withContext(Dispatchers.IO) { remote.touchUp(x2, y2, 0) }
                    buildJsonObject {
                        put("ok", true)
                        put("backend", "remote_service_native")
                        put("action", "swipe")
                        put("displayId", displayId)
                        put("x", x1)
                        put("y", y1)
                        put("x2", x2)
                        put("y2", y2)
                        put("durationMs", durationMs)
                        put("headlessWake", wakeInfo)
                    }
                }

                "key", "keyevent" -> {
                    val rawKey = body["key"]?.jsonPrimitive?.contentOrNull?.trim()?.uppercase().orEmpty()
                    val keyCode = parseAndroidKeyCode(rawKey)
                        ?: return fail("invalid_argument", "不支持的按键: $rawKey（支持 BACK / HOME / ENTER / 数字 keyCode）")
                    val sent = withContext(Dispatchers.IO) { remote.sendKey(keyCode, 0) }
                    buildJsonObject {
                        put("ok", sent)
                        put("backend", "remote_service_native")
                        put("action", "key")
                        put("displayId", displayId)
                        put("key", rawKey)
                        put("keyCode", keyCode)
                        put("headlessWake", wakeInfo)
                    }
                }

                else -> fail("invalid_argument", "不支持的 input action: $action（支持 tap / swipe / key）")
            }
        } finally {
            if (wasIdle && compositionService.state.value.isIdle) {
                delay(200L)
                withContext(Dispatchers.IO) { runCatching { remote.setUserActivityKeepAlive(false) } }
            }
        }
    }

    private fun parseAndroidKeyCode(raw: String): Int? {
        if (raw.isEmpty()) return null
        raw.toIntOrNull()?.let { return it }
        return when (raw) {
            "BACK", "KEYCODE_BACK" -> KeyEvent.KEYCODE_BACK
            "HOME", "KEYCODE_HOME" -> KeyEvent.KEYCODE_HOME
            "ENTER", "KEYCODE_ENTER" -> KeyEvent.KEYCODE_ENTER
            "ESC", "ESCAPE", "KEYCODE_ESCAPE" -> KeyEvent.KEYCODE_ESCAPE
            else -> runCatching { KeyEvent.keyCodeFromString(raw) }.getOrNull()?.takeIf { it > 0 }
        }
    }

    // ---------------------------------------------------------------- 游戏生命周期与设置

    override suspend fun launchGame(clientType: String?): JsonObject {
        awaitTaskChainLoaded()
        val resolved = normalizeClientType(clientType ?: taskChainState.clientType)
        val ok = compositionService.launchGame(resolved)
        return buildJsonObject {
            put("ok", ok)
            put("clientType", resolved)
            put("packageName", Packages[resolved] ?: "")
        }
    }

    override suspend fun closeGame(clientType: String?): JsonObject {
        awaitTaskChainLoaded()
        val resolved = normalizeClientType(clientType ?: taskChainState.clientType)
        val pkg = Packages[resolved] ?: return fail("invalid_argument", "未知客户端类型: $resolved")
        val ok = compositionService.closeGame(pkg)
        return buildJsonObject {
            put("ok", ok)
            put("clientType", resolved)
            put("packageName", pkg)
        }
    }

    override suspend fun getSettings(): JsonObject = buildJsonObject {
        put("ok", true)
        put("runMode", appSettings.runMode.value.name)
        put("startupBackend", appSettings.startupBackend.value.name)
        put("updateSource", appSettings.updateSource.value.name)
        put("muteOnGameLaunch", appSettings.muteOnGameLaunch.value)
        put("tasksOverrideEnabled", appSettings.tasksOverrideEnabled.value)
    }

    override suspend fun updateSettings(body: JsonObject): JsonObject {
        body["runMode"]?.jsonPrimitive?.contentOrNull?.let { raw ->
            val mode = RunMode.entries.find { it.name.equals(raw.trim(), ignoreCase = true) }
                ?: return fail("invalid_argument", "无效 runMode: $raw，可选: BACKGROUND / FOREGROUND")
            appSettings.setRunMode(mode)
        }
        body["muteOnGameLaunch"]?.jsonPrimitive?.booleanOrNull?.let {
            appSettings.setMuteOnGameLaunch(it)
        }
        body["tasksOverrideEnabled"]?.jsonPrimitive?.booleanOrNull?.let {
            appSettings.setTasksOverrideEnabled(it)
            resourceLoader.invalidate()
        }
        return getSettings()
    }

    // ---------------------------------------------------------------- 内部工具

    private suspend fun awaitTaskChainLoaded() {
        withTimeoutOrNull(5_000L) { taskChainState.isLoaded.first { it } }
    }

    private fun resolveProfile(idOrName: String): TaskProfile? {
        val list = taskChainState.profiles.value
        return list.find { it.id == idOrName }
            ?: list.find { it.name.equals(idOrName, ignoreCase = true) }
    }

    private fun buildAdhocChain(
        tasksArray: JsonArray,
        clientOverride: String?,
        allowDefaultConsumables: Boolean,
        warnings: MutableList<String>,
    ): List<TaskChainNode> {
        val normalizedClient = clientOverride?.takeIf { it.isNotBlank() }?.let(::normalizeClientType)
        val nodes = mutableListOf<TaskChainNode>()

        for ((index, el) in tasksArray.withIndex()) {
            val item = el.jsonObject
            val rawType = item["type"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
            val info = resolveTaskTypeInfo(rawType)
                ?: throw IllegalArgumentException(
                    "未知任务类型: '$rawType'，可用类型: ${TaskTypeInfo.entries.joinToString { shortTypeName(defaultFullType(it)) }}",
                )

            val defaultCfg = info.defaultConfig()
            val baseObj = json.encodeToJsonElement(TaskParamProvider.serializer(), defaultCfg).jsonObject
            val merged = LinkedHashMap<String, JsonElement>(baseObj)
            val paramsObj = item["params"] as? JsonObject ?: JsonObject(emptyMap())

            for ((k, v) in paramsObj) {
                if (k == "type") continue
                if (k !in baseObj) {
                    warnings += "任务[$index] ${info.name} 传入未识别字段 '$k'（已被忽略或由上游默认处理）"
                }
                merged[k] = v
            }

            if (normalizedClient != null && "clientType" in merged && "clientType" !in paramsObj) {
                merged["clientType"] = JsonPrimitive(normalizedClient)
            } else if ("clientType" in merged) {
                val cur = merged["clientType"]?.jsonPrimitive?.contentOrNull.orEmpty()
                if (cur.isNotEmpty()) {
                    merged["clientType"] = JsonPrimitive(normalizeClientType(cur))
                }
            }

            // 理智药 / 源石安全阀：避免仅打开开关未指定数量时误继承默认值吃光库存
            if (!allowDefaultConsumables) {
                if (merged["useMedicine"]?.jsonPrimitive?.booleanOrNull == true && "medicineNumber" !in paramsObj) {
                    merged["medicineNumber"] = JsonPrimitive(1)
                    warnings += "任务[$index] 开启了 useMedicine 但未传 medicineNumber，已安全限制为 1"
                }
                if (merged["useStone"]?.jsonPrimitive?.booleanOrNull == true && "stoneNumber" !in paramsObj) {
                    merged["stoneNumber"] = JsonPrimitive(1)
                    warnings += "任务[$index] 开启了 useStone 但未传 stoneNumber，已安全限制为 1"
                }
            }

            // 锁定多态 discriminator 防止调用方覆盖破坏反序列化
            merged["type"] = baseObj["type"]!!
            val config = json.decodeFromJsonElement(TaskParamProvider.serializer(), JsonObject(merged))
            val nodeName = item["name"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() }
                ?: info.defaultName(context)
            val enabled = item["enabled"]?.jsonPrimitive?.booleanOrNull ?: true

            nodes += TaskChainNode(
                id = "cli-${UUID.randomUUID()}",
                name = nodeName,
                enabled = enabled,
                order = index,
                config = config,
            )
        }
        return nodes
    }

    private fun resolveTaskTypeInfo(raw: String): TaskTypeInfo? {
        if (raw.isEmpty()) return null
        val key = raw.trim()
        val alias = TASK_TYPE_ALIASES[key.lowercase()] ?: key
        for (info in TaskTypeInfo.entries) {
            if (info.name.equals(alias, ignoreCase = true)) return info
            val full = defaultFullType(info)
            val simple = full.substringAfterLast('.')
            val short = shortTypeName(full)
            if (full.equals(alias, ignoreCase = true) ||
                simple.equals(alias, ignoreCase = true) ||
                short.equals(alias, ignoreCase = true)
            ) {
                return info
            }
        }
        return null
    }

    private fun defaultFullType(info: TaskTypeInfo): String {
        val obj = json.encodeToJsonElement(TaskParamProvider.serializer(), info.defaultConfig()).jsonObject
        return obj["type"]?.jsonPrimitive?.contentOrNull.orEmpty()
    }

    private fun resolveMaaTaskType(raw: String): MaaTaskType? {
        val key = raw.trim()
        return MaaTaskType.fromValue(key)
            ?: MaaTaskType.entries.find {
                it.value.equals(key, ignoreCase = true) || it.name.equals(key, ignoreCase = true)
            }
    }

    private fun normalizeClientType(raw: String): String {
        val trimmed = raw.trim()
        val mapped = CLIENT_ALIASES[trimmed.lowercase()] ?: trimmed
        if (Packages[mapped] == null) {
            throw IllegalArgumentException(
                "未知 clientType: '$raw'，可选: ${Packages.defaults.keys.joinToString()}",
            )
        }
        return mapped
    }

    private fun encodeStartResult(
        result: MaaCompositionService.StartResult,
        clientType: String,
        taskTypes: List<String>,
    ): JsonObject = when (result) {
        is MaaCompositionService.StartResult.Success -> buildJsonObject {
            put("ok", true)
            put("started", true)
            put("maaVersion", result.version)
            put("clientType", clientType)
            put("tasks", buildJsonArray { taskTypes.forEach { add(JsonPrimitive(it)) } })
        }

        is MaaCompositionService.StartResult.AlreadyRunning -> fail("already_running", "任务已在运行中")
        else -> fail(
            "start_failed",
            resolveStartResultMessage(result)?.resolve(context) ?: result.javaClass.simpleName,
        )
    }

    private fun encodeProfileSummary(p: TaskProfile, active: Boolean): JsonObject = buildJsonObject {
        put("id", p.id)
        put("name", p.name)
        put("active", active)
        put("runDurationLimitMinutes", p.runDurationLimitMinutes?.let(::JsonPrimitive) ?: JsonNull)
        put("tasks", buildJsonArray {
            p.chain.filter { it.enabled }.forEach { node ->
                val full = json.encodeToJsonElement(TaskParamProvider.serializer(), node.config)
                    .jsonObject["type"]?.jsonPrimitive?.contentOrNull.orEmpty()
                add(
                    buildJsonObject {
                        put("id", node.id)
                        put("name", node.name)
                        put("type", shortTypeName(full))
                    },
                )
            }
        })
    }

    private fun encodeProfileDetail(p: TaskProfile, active: Boolean): JsonObject = buildJsonObject {
        put("id", p.id)
        put("name", p.name)
        put("active", active)
        put("runDurationLimitMinutes", p.runDurationLimitMinutes?.let(::JsonPrimitive) ?: JsonNull)
        put("chain", buildJsonArray {
            p.chain.forEach { node ->
                add(
                    buildJsonObject {
                        put("id", node.id)
                        put("name", node.name)
                        put("enabled", node.enabled)
                        put("order", node.order)
                        put("config", json.encodeToJsonElement(TaskParamProvider.serializer(), node.config))
                    },
                )
            }
        })
    }

    private fun encodeTaskRunInfo(info: TaskRunInfo): JsonObject = buildJsonObject {
        put("taskId", info.taskId)
        put("taskChain", info.taskChain)
        put("status", info.status.name)
        info.slot?.nodeId?.let { put("nodeId", it) }
        info.logName?.resolve(context)?.let { put("displayName", it) }
    }

    private fun encodeLogItem(item: LogItem): JsonObject = buildJsonObject {
        put("id", item.id)
        put("timestampMillis", item.timestampMillis)
        put("time", item.formattedTime)
        put("level", item.level.name)
        put("kind", item.kind.name)
        put("content", item.content)
        item.task?.let { put("task", it) }
        item.tooltip?.let { put("tooltip", it) }
    }

    private fun encodeSchedule(s: ScheduleStrategy): JsonObject {
        val next = scheduleAlarmManager.computeNextTrigger(s)
        return buildJsonObject {
            put("id", s.id)
            put("name", s.name)
            put("enabled", s.enabled)
            put("scheduleType", s.scheduleType.name)
            put("profileId", s.profileId)
            put("nextTrigger", next?.toString() ?: "")
            s.lastExecutedAt?.let { put("lastExecutedAt", it) }
            s.lastResult?.let { put("lastResult", it.name) }
            s.lastResultMessage?.let { put("lastResultMessage", it) }
        }
    }

    private fun encodeUpdateProcessState(state: UpdateProcessState): JsonObject = when (state) {
        is UpdateProcessState.Idle -> buildJsonObject { put("state", "IDLE") }
        is UpdateProcessState.Downloading -> buildJsonObject {
            put("state", "DOWNLOADING")
            put("progress", state.progress)
            put("speed", state.speed)
            put("downloaded", state.downloaded)
            put("total", state.total)
        }

        is UpdateProcessState.Extracting -> buildJsonObject {
            put("state", "EXTRACTING")
            put("progress", state.progress)
            put("current", state.current)
            put("total", state.total)
        }

        is UpdateProcessState.Deferred -> buildJsonObject { put("state", "DEFERRED") }
        is UpdateProcessState.Installing -> buildJsonObject { put("state", "INSTALLING") }
        is UpdateProcessState.Success -> buildJsonObject { put("state", "SUCCESS") }
        is UpdateProcessState.Failed -> buildJsonObject {
            put("state", "FAILED")
            put("error", state.error.text.resolve(context))
        }
    }

    private fun remoteStateName(state: RemoteServiceManager.ServiceState): String = when (state) {
        is RemoteServiceManager.ServiceState.Disconnected -> "DISCONNECTED"
        is RemoteServiceManager.ServiceState.Connecting -> "CONNECTING"
        is RemoteServiceManager.ServiceState.Died -> "DIED"
        is RemoteServiceManager.ServiceState.Connected -> "CONNECTED"
        is RemoteServiceManager.ServiceState.Error -> "ERROR: ${state.exception.message ?: state.exception.javaClass.simpleName}"
    }

    private fun shortTypeName(full: String): String =
        full.substringAfterLast('.').removeSuffix("Config").ifEmpty { full }

    private fun jsonValueType(v: JsonElement): String = when (v) {
        is JsonNull -> "null"
        is JsonArray -> "array"
        is JsonObject -> "object"
        is JsonPrimitive -> when {
            v.isString -> "string"
            v.booleanOrNull != null -> "boolean"
            v.intOrNull != null -> "integer"
            else -> "number"
        }
    }

    private fun fail(code: String, message: String): JsonObject = buildJsonObject {
        put("ok", false)
        put("code", code)
        put("error", message)
    }

    private companion object {
        val TASK_TYPE_ALIASES = mapOf(
            "startup" to "WakeUp",
            "wakeup" to "WakeUp",
            "recruit" to "Recruit",
            "recruiting" to "Recruit",
            "infrast" to "Infrast",
            "base" to "Infrast",
            "fight" to "Fight",
            "combat" to "Fight",
            "mall" to "Mall",
            "award" to "Award",
            "mission" to "Award",
            "roguelike" to "Roguelike",
            "auto_roguelike" to "Roguelike",
            "userdata" to "UserDataUpdate",
            "userdataupdate" to "UserDataUpdate",
            "depotmaintain" to "DepotMaintain",
            "switchtheme" to "SwitchTheme",
            "operprogress" to "OperProgress",
        )

        val CLIENT_ALIASES = mapOf(
            "official" to "Official",
            "官服" to "Official",
            "国服" to "Official",
            "cn" to "Official",
            "bilibili" to "Bilibili",
            "b服" to "Bilibili",
            "yostaren" to "YoStarEN",
            "en" to "YoStarEN",
            "国际服" to "YoStarEN",
            "美服" to "YoStarEN",
            "yostarjp" to "YoStarJP",
            "jp" to "YoStarJP",
            "日服" to "YoStarJP",
            "yostarkr" to "YoStarKR",
            "kr" to "YoStarKR",
            "韩服" to "YoStarKR",
            "txwy" to "txwy",
            "繁中" to "txwy",
            "繁中服" to "txwy",
        )
    }
}
