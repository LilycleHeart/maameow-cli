package com.aliothmoon.maameow.cli

import com.aliothmoon.maameow.utils.JsonUtils
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put

/**
 * 版本化 REST + SSE 路由表（`/api/v1` 前缀）。
 *
 * 只依赖 MeowGateway 抽象接口，不直接接触 MAA-Meow 内部业务类。
 */
internal class CliRouter(
    private val gateway: MeowGateway,
) {
    suspend fun dispatch(req: CliHttpRequest): CliHttpResponse {
        val m = req.method
        val p = req.path.trimEnd('/').ifEmpty { "/" }

        // 健康探测与基础诊断
        if (m == "GET" && p == "/api/v1/health") {
            return ok(gateway.health())
        }
        if (m == "GET" && p == "/api/v1/doctor") {
            return ok(gateway.doctor())
        }
        if (m == "GET" && p == "/api/v1/status") {
            return ok(gateway.status())
        }
        if (m == "GET" && p == "/api/v1/capabilities") {
            return ok(gateway.capabilities())
        }

        // 任务执行与控制
        if (m == "POST" && p == "/api/v1/run") {
            return resultResponse(gateway.run(parseJsonBody(req)))
        }
        if (m == "POST" && p == "/api/v1/raw") {
            return resultResponse(gateway.runRaw(parseJsonBody(req)))
        }
        if (m == "POST" && p == "/api/v1/stop") {
            val body = parseJsonBodyOrEmpty(req)
            val closeGame = body["closeGame"]?.jsonPrimitive?.booleanOrNull ?: false
            return ok(gateway.stop(closeGame))
        }

        // Profile 管理
        if (m == "GET" && p == "/api/v1/profiles") {
            return ok(gateway.listProfiles())
        }
        if (m == "POST" && p == "/api/v1/profiles") {
            val body = parseJsonBodyOrEmpty(req)
            val name = body["name"]?.jsonPrimitive?.contentOrNull
            return CliHttpResponse.Json(201, gateway.createProfile(name))
        }
        if (p.startsWith("/api/v1/profiles/")) {
            val tail = p.removePrefix("/api/v1/profiles/")
            if (m == "POST" && tail.endsWith("/switch")) {
                val id = tail.removeSuffix("/switch")
                return resultResponse(gateway.switchProfile(id))
            }
            if (!tail.contains('/')) {
                return when (m) {
                    "GET" -> {
                        val found = gateway.getProfile(tail)
                            ?: return notFound("profile not found: $tail")
                        ok(found)
                    }

                    "PATCH" -> resultResponse(gateway.updateProfile(tail, parseJsonBody(req)))
                    "DELETE" -> resultResponse(gateway.deleteProfile(tail))
                    else -> methodNotAllowed()
                }
            }
        }

        // 抄作业 Copilot
        if (m == "GET" && p == "/api/v1/copilot/search") {
            return resultResponse(gateway.searchCopilot(req.query))
        }
        if (m == "POST" && p == "/api/v1/copilot/inspect") {
            return resultResponse(gateway.inspectCopilot(parseJsonBody(req)))
        }
        if (m == "POST" && p == "/api/v1/copilot/run") {
            return resultResponse(gateway.runCopilot(parseJsonBody(req)))
        }

        // 结构化识别数据
        if (m == "GET" && p == "/api/v1/data/operbox") {
            return ok(gateway.getOperBox(req.query["profileId"]))
        }
        if (m == "GET" && p == "/api/v1/data/depot") {
            return ok(gateway.getDepot(req.query["profileId"]))
        }

        // 日志、SSE 实时事件流、虚拟屏截图
        if (m == "GET" && p == "/api/v1/logs") {
            val tail = req.query["tail"]?.toIntOrNull()?.coerceIn(1, 2000) ?: 100
            val sinceId = req.query["sinceId"]?.toLongOrNull()
            return ok(gateway.getLogs(tail, sinceId))
        }
        if (m == "GET" && p == "/api/v1/events") {
            val sinceLogId = req.query["sinceLogId"]?.toLongOrNull()
            return CliHttpResponse.Sse(gateway.streamEvents(sinceLogId))
        }
        if (m == "GET" && p == "/api/v1/screenshot") {
            val jpeg = gateway.captureScreenshotJpeg()
                ?: return CliHttpResponse.Json(
                    503,
                    buildJsonObject {
                        put("ok", false)
                        put("code", "screenshot_unavailable")
                        put("error", "虚拟屏当前无可用画面或提权服务未连接")
                    },
                )
            return CliHttpResponse.Bytes(200, "image/jpeg", jpeg)
        }

        // 定时策略
        if (m == "GET" && p == "/api/v1/schedules") {
            return ok(gateway.listSchedules())
        }
        if (m == "POST" && p.startsWith("/api/v1/schedules/") && p.endsWith("/enabled")) {
            val id = p.removePrefix("/api/v1/schedules/").removeSuffix("/enabled")
            val body = parseJsonBody(req)
            val enabled = body["enabled"]?.jsonPrimitive?.booleanOrNull
                ?: throw IllegalArgumentException("missing boolean field: enabled")
            return resultResponse(gateway.setScheduleEnabled(id, enabled))
        }

        // 资源版本与更新
        if (m == "GET" && p == "/api/v1/resource/status") {
            return ok(gateway.resourceStatus())
        }
        if (m == "POST" && p == "/api/v1/resource/check") {
            return ok(gateway.checkResourceUpdate())
        }
        if (m == "POST" && p == "/api/v1/resource/update") {
            val body = parseJsonBodyOrEmpty(req)
            val source = body["source"]?.jsonPrimitive?.contentOrNull
            return resultResponse(gateway.downloadResourceUpdate(source))
        }
        if (m == "POST" && p == "/api/v1/resource/hot-update") {
            val body = parseJsonBodyOrEmpty(req)
            val client = body["clientType"]?.jsonPrimitive?.contentOrNull
                ?: body["client"]?.jsonPrimitive?.contentOrNull
            return resultResponse(gateway.hotUpdateResources(client))
        }

        // 任务覆写与原生导航模板热重载
        if (m == "GET" && p == "/api/v1/overrides/tasks") {
            return ok(gateway.getTaskOverrides())
        }
        if (m == "POST" && p == "/api/v1/overrides/tasks") {
            return resultResponse(gateway.updateTaskOverrides(parseJsonBody(req)))
        }

        // 后台虚拟屏原生触控与按键（息屏可用）
        if (m == "POST" && p == "/api/v1/input") {
            return resultResponse(gateway.dispatchInput(parseJsonBody(req)))
        }

        // 游戏生命周期
        if (m == "POST" && p == "/api/v1/game/launch") {
            val body = parseJsonBodyOrEmpty(req)
            return resultResponse(gateway.launchGame(body["clientType"]?.jsonPrimitive?.contentOrNull))
        }
        if (m == "POST" && p == "/api/v1/game/close") {
            val body = parseJsonBodyOrEmpty(req)
            return resultResponse(gateway.closeGame(body["clientType"]?.jsonPrimitive?.contentOrNull))
        }

        // 运行设置
        if (m == "GET" && p == "/api/v1/settings") {
            return ok(gateway.getSettings())
        }
        if (m == "PATCH" && p == "/api/v1/settings") {
            return resultResponse(gateway.updateSettings(parseJsonBody(req)))
        }

        return notFound("unknown route: $m $p")
    }

    private fun parseJsonBody(req: CliHttpRequest): JsonObject {
        val text = req.bodyText().trim()
        if (text.isEmpty()) throw IllegalArgumentException("JSON request body is required")
        return try {
            JsonUtils.common.parseToJsonElement(text).jsonObject
        } catch (e: Exception) {
            throw IllegalArgumentException("invalid JSON body: ${e.message}")
        }
    }

    private fun parseJsonBodyOrEmpty(req: CliHttpRequest): JsonObject {
        val text = req.bodyText().trim()
        if (text.isEmpty()) return JsonObject(emptyMap())
        return parseJsonBody(req)
    }

    private fun ok(payload: JsonObject) = CliHttpResponse.Json(200, payload)

    private fun resultResponse(payload: JsonObject): CliHttpResponse.Json {
        val isOk = payload["ok"]?.jsonPrimitive?.booleanOrNull ?: true
        val status = if (isOk) {
            200
        } else {
            when (payload["code"]?.jsonPrimitive?.contentOrNull) {
                "not_found" -> 404
                "already_running", "conflict" -> 409
                "invalid_argument", "validation_failed" -> 400
                "service_unavailable" -> 503
                else -> 400
            }
        }
        return CliHttpResponse.Json(status, payload)
    }

    private fun notFound(msg: String) = CliHttpResponse.Json(
        404,
        buildJsonObject {
            put("ok", false)
            put("code", "not_found")
            put("error", msg)
        },
    )

    private fun methodNotAllowed() = CliHttpResponse.Json(
        405,
        buildJsonObject {
            put("ok", false)
            put("code", "method_not_allowed")
            put("error", "method not allowed")
        },
    )
}
