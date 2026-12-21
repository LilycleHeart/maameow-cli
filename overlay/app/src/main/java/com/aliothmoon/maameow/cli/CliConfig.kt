package com.aliothmoon.maameow.cli

import android.content.Context
import com.aliothmoon.maameow.data.config.MaaPathConfig
import com.aliothmoon.maameow.utils.JsonUtils
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import timber.log.Timber
import java.io.File
import java.security.SecureRandom

/**
 * CLI 服务运行配置，读写于外置目录 /sdcard/Android/data/<pkg>/files/Maa/cli.json。
 *
 * 全部使用 JsonObject 手工读写，不依赖 @Serializable 反射，确保在 R8 混淆下 0 风险。
 */
internal data class CliConfig(
    val enabled: Boolean = DEFAULT_ENABLED,
    val host: String = DEFAULT_HOST,
    val port: Int = DEFAULT_PORT,
    val token: String,
    val configFile: File,
) {
    companion object {
        const val DEFAULT_ENABLED = true
        const val DEFAULT_HOST = "127.0.0.1"
        const val DEFAULT_PORT = 39002
        const val CONFIG_FILE_NAME = "cli.json"

        fun loadOrCreate(context: Context, pathConfig: MaaPathConfig): CliConfig {
            val file = resolveConfigFile(context, pathConfig)
            val existing = readJsonObject(file)
            val enabled = existing?.get("enabled")?.jsonPrimitive?.booleanOrNull ?: DEFAULT_ENABLED
            val host = existing?.get("host")?.jsonPrimitive?.contentOrNull
                ?.trim()?.takeIf { it.isNotEmpty() } ?: DEFAULT_HOST
            val port = existing?.get("port")?.jsonPrimitive?.intOrNull
                ?.takeIf { it in 1024..65535 } ?: DEFAULT_PORT
            val existingToken = existing?.get("token")?.jsonPrimitive?.contentOrNull
                ?.trim()?.takeIf { it.length >= 16 }
            val token = existingToken ?: generateToken()

            val config = CliConfig(
                enabled = enabled,
                host = host,
                port = port,
                token = token,
                configFile = file,
            )
            if (existing == null || existingToken == null) {
                persist(config)
            }
            return config
        }

        private fun resolveConfigFile(context: Context, pathConfig: MaaPathConfig): File {
            val external = File(pathConfig.rootDir, CONFIG_FILE_NAME)
            val externalReady = runCatching {
                external.parentFile?.mkdirs()
                external.parentFile?.canWrite() == true
            }.getOrDefault(false)
            if (externalReady) return external
            val fallbackDir = File(context.filesDir, "maa").apply { mkdirs() }
            return File(fallbackDir, CONFIG_FILE_NAME)
        }

        private fun readJsonObject(file: File): JsonObject? {
            if (!file.isFile) return null
            return runCatching {
                JsonUtils.common.parseToJsonElement(file.readText(Charsets.UTF_8)).jsonObject
            }.onFailure {
                Timber.w(it, "CliConfig: 解析 %s 失败，将回退默认配置", file.absolutePath)
            }.getOrNull()
        }

        private fun persist(config: CliConfig) {
            runCatching {
                config.configFile.parentFile?.mkdirs()
                val obj = buildJsonObject {
                    put("enabled", JsonPrimitive(config.enabled))
                    put("host", JsonPrimitive(config.host))
                    put("port", JsonPrimitive(config.port))
                    put("token", JsonPrimitive(config.token))
                    put("protocol", JsonPrimitive("v1"))
                }
                val tmp = File(config.configFile.parentFile, "${config.configFile.name}.tmp")
                tmp.writeText(obj.toString() + "\n", Charsets.UTF_8)
                if (!tmp.renameTo(config.configFile)) {
                    config.configFile.writeText(obj.toString() + "\n", Charsets.UTF_8)
                    tmp.delete()
                }
            }.onFailure {
                Timber.w(it, "CliConfig: 写入 %s 失败", config.configFile.absolutePath)
            }
        }

        private fun generateToken(): String {
            val bytes = ByteArray(24)
            SecureRandom().nextBytes(bytes)
            val sb = StringBuilder(bytes.size * 2)
            for (b in bytes) {
                sb.append(String.format("%02x", b.toInt() and 0xFF))
            }
            return sb.toString()
        }
    }
}
