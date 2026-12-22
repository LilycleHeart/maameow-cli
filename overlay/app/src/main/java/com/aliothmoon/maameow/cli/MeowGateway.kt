package com.aliothmoon.maameow.cli

import kotlinx.coroutines.flow.Flow
import kotlinx.serialization.json.JsonObject

internal data class CliSseEvent(
    val event: String,
    val data: JsonObject,
    val id: String? = null,
)

/**
 * CLI 路由层与 MAA-Meow 内部实现之间的稳定隔离接口。
 *
 * 约定：此接口与 CliRouter / CliHttpServer 不引用任何 MAA-Meow 业务类；
 * 所有上游内部依赖全部收敛在 MeowAdapter.kt 单一文件中。
 */
internal interface MeowGateway {
    fun health(): JsonObject
    suspend fun doctor(): JsonObject
    suspend fun status(): JsonObject
    suspend fun capabilities(): JsonObject

    suspend fun run(body: JsonObject): JsonObject
    suspend fun runRaw(body: JsonObject): JsonObject
    suspend fun stop(closeGame: Boolean): JsonObject

    suspend fun listProfiles(): JsonObject
    suspend fun getProfile(idOrName: String): JsonObject?
    suspend fun createProfile(name: String?): JsonObject
    suspend fun switchProfile(idOrName: String): JsonObject
    suspend fun updateProfile(idOrName: String, body: JsonObject): JsonObject
    suspend fun deleteProfile(idOrName: String): JsonObject

    suspend fun searchCopilot(query: Map<String, String>): JsonObject
    suspend fun inspectCopilot(body: JsonObject): JsonObject
    suspend fun runCopilot(body: JsonObject): JsonObject

    suspend fun getOperBox(profileId: String?): JsonObject
    suspend fun getDepot(profileId: String?): JsonObject

    suspend fun getLogs(tail: Int, sinceId: Long?): JsonObject
    fun streamEvents(sinceLogId: Long?): Flow<CliSseEvent>
    suspend fun captureScreenshotJpeg(): ByteArray?

    suspend fun listSchedules(): JsonObject
    suspend fun setScheduleEnabled(id: String, enabled: Boolean): JsonObject

    suspend fun resourceStatus(): JsonObject
    suspend fun checkResourceUpdate(): JsonObject
    suspend fun downloadResourceUpdate(sourceName: String?): JsonObject
    suspend fun hotUpdateResources(clientType: String?): JsonObject

    suspend fun getTaskOverrides(): JsonObject
    suspend fun updateTaskOverrides(body: JsonObject): JsonObject

    suspend fun dispatchInput(body: JsonObject): JsonObject

    suspend fun launchGame(clientType: String?): JsonObject
    suspend fun closeGame(clientType: String?): JsonObject

    suspend fun getSettings(): JsonObject
    suspend fun updateSettings(body: JsonObject): JsonObject
}
