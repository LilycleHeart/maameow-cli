package com.aliothmoon.maameow.cli

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import timber.log.Timber
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.net.URLDecoder
import java.nio.charset.StandardCharsets
import java.security.MessageDigest

internal data class CliHttpRequest(
    val method: String,
    val path: String,
    val query: Map<String, String>,
    val headers: Map<String, String>,
    val body: ByteArray,
) {
    fun bodyText(): String = body.toString(StandardCharsets.UTF_8)
}

internal sealed interface CliHttpResponse {
    data class Json(val status: Int, val payload: JsonObject) : CliHttpResponse
    data class Bytes(
        val status: Int,
        val contentType: String,
        val data: ByteArray,
    ) : CliHttpResponse

    data class Sse(val events: Flow<CliSseEvent>) : CliHttpResponse
}

/**
 * 基于纯 JDK ServerSocket 的轻量 HTTP/1.1 服务器，0 额外第三方依赖。
 * 支持 JSON、二进制 JPEG 截图以及 SSE 实时流。
 */
internal class CliHttpServer(
    private val config: CliConfig,
    private val router: CliRouter,
    private val scope: CoroutineScope,
) {
    @Volatile
    private var serverSocket: ServerSocket? = null
    private var acceptJob: Job? = null

    fun start() {
        if (acceptJob?.isActive == true) return
        acceptJob = scope.launch(Dispatchers.IO) {
            val addr = InetAddress.getByName(config.host)
            val ss = ServerSocket(config.port, 32, addr)
            serverSocket = ss
            Timber.i(
                "CliHttpServer: listening on http://%s:%d (config=%s)",
                config.host,
                config.port,
                config.configFile.absolutePath,
            )
            try {
                while (isActive && !ss.isClosed) {
                    val client = try {
                        ss.accept()
                    } catch (e: SocketException) {
                        if (!isActive || ss.isClosed) break
                        Timber.w(e, "CliHttpServer: accept failed")
                        continue
                    }
                    scope.launch(Dispatchers.IO) {
                        handleClient(client)
                    }
                }
            } finally {
                runCatching { ss.close() }
                serverSocket = null
            }
        }
    }

    fun stop() {
        acceptJob?.cancel()
        acceptJob = null
        runCatching { serverSocket?.close() }
        serverSocket = null
    }

    private suspend fun handleClient(socket: Socket) {
        socket.use { sock ->
            sock.soTimeout = READ_TIMEOUT_MS
            val input = BufferedInputStream(sock.getInputStream())
            val output = sock.getOutputStream()

            val request = try {
                readRequest(input) ?: return
            } catch (e: RequestTooLargeException) {
                writeJson(output, 413, errorJson("payload_too_large", e.message ?: "body too large"))
                return
            } catch (e: Exception) {
                writeJson(output, 400, errorJson("bad_request", e.message ?: "malformed HTTP request"))
                return
            }

            if (request.path != "/api/v1/health" && !isAuthorized(request)) {
                writeJson(output, 401, errorJson("unauthorized", "missing or invalid bearer token"))
                return
            }

            val response = try {
                router.dispatch(request)
            } catch (e: CancellationException) {
                throw e
            } catch (e: IllegalArgumentException) {
                CliHttpResponse.Json(400, errorJson("invalid_argument", e.message ?: "bad argument"))
            } catch (e: Exception) {
                Timber.w(e, "CliHttpServer: unhandled error for %s %s", request.method, request.path)
                CliHttpResponse.Json(500, errorJson("internal_error", e.message ?: e.javaClass.simpleName))
            }

            when (response) {
                is CliHttpResponse.Json -> writeJson(output, response.status, response.payload)
                is CliHttpResponse.Bytes -> writeBytes(output, response.status, response.contentType, response.data)
                is CliHttpResponse.Sse -> {
                    sock.soTimeout = 0
                    writeSse(output, response.events)
                }
            }
        }
    }

    private fun isAuthorized(req: CliHttpRequest): Boolean {
        val header = req.headers["authorization"]?.trim().orEmpty()
        val fromHeader = if (header.startsWith("Bearer ", ignoreCase = true)) {
            header.substring(7).trim()
        } else {
            ""
        }
        val candidate = fromHeader.ifEmpty { req.query["token"].orEmpty() }
        if (candidate.isEmpty()) return false
        return MessageDigest.isEqual(
            candidate.toByteArray(StandardCharsets.UTF_8),
            config.token.toByteArray(StandardCharsets.UTF_8),
        )
    }

    private fun readRequest(input: BufferedInputStream): CliHttpRequest? {
        val requestLine = readLine(input) ?: return null
        if (requestLine.isEmpty()) return null
        val parts = requestLine.split(' ')
        if (parts.size < 2) throw IllegalArgumentException("invalid request line")
        val method = parts[0].uppercase()
        val rawTarget = parts[1]
        val qIdx = rawTarget.indexOf('?')
        val rawPath = if (qIdx >= 0) rawTarget.substring(0, qIdx) else rawTarget
        val path = decodeUrlComponent(rawPath)
        val query = if (qIdx >= 0) parseQuery(rawTarget.substring(qIdx + 1)) else emptyMap()

        val headers = LinkedHashMap<String, String>()
        var headerLines = 0
        while (true) {
            val line = readLine(input) ?: break
            if (line.isEmpty()) break
            headerLines++
            if (headerLines > MAX_HEADERS) throw IllegalArgumentException("too many headers")
            val sep = line.indexOf(':')
            if (sep > 0) {
                val key = line.substring(0, sep).trim().lowercase()
                val value = line.substring(sep + 1).trim()
                headers[key] = value
            }
        }

        val contentLength = headers["content-length"]?.toIntOrNull() ?: 0
        if (contentLength < 0 || contentLength > MAX_BODY_BYTES) {
            throw RequestTooLargeException("Content-Length $contentLength exceeds limit $MAX_BODY_BYTES")
        }
        val body = if (contentLength > 0) {
            val buf = ByteArray(contentLength)
            var offset = 0
            while (offset < contentLength) {
                val read = input.read(buf, offset, contentLength - offset)
                if (read < 0) break
                offset += read
            }
            if (offset == contentLength) buf else buf.copyOf(offset)
        } else {
            ByteArray(0)
        }

        return CliHttpRequest(
            method = method,
            path = path,
            query = query,
            headers = headers,
            body = body,
        )
    }

    private fun readLine(input: BufferedInputStream): String? {
        val out = ByteArrayOutputStream(128)
        var sawAny = false
        while (true) {
            val b = input.read()
            if (b < 0) {
                return if (!sawAny) null else out.toString(StandardCharsets.UTF_8.name())
            }
            sawAny = true
            if (b == '\n'.code) break
            if (b != '\r'.code) {
                if (out.size() >= MAX_LINE_BYTES) throw IllegalArgumentException("header line too long")
                out.write(b)
            }
        }
        return out.toString(StandardCharsets.UTF_8.name())
    }

    private fun parseQuery(raw: String): Map<String, String> {
        if (raw.isEmpty()) return emptyMap()
        val out = LinkedHashMap<String, String>()
        for (pair in raw.split('&')) {
            if (pair.isEmpty()) continue
            val eq = pair.indexOf('=')
            if (eq >= 0) {
                val k = decodeUrlComponent(pair.substring(0, eq))
                val v = decodeUrlComponent(pair.substring(eq + 1))
                out[k] = v
            } else {
                out[decodeUrlComponent(pair)] = ""
            }
        }
        return out
    }

    private fun decodeUrlComponent(value: String): String =
        runCatching { URLDecoder.decode(value, StandardCharsets.UTF_8.name()) }.getOrDefault(value)

    private fun writeJson(output: OutputStream, status: Int, obj: JsonObject) {
        writeBytes(
            output = output,
            status = status,
            contentType = "application/json; charset=utf-8",
            data = (obj.toString() + "\n").toByteArray(StandardCharsets.UTF_8),
        )
    }

    private fun writeBytes(
        output: OutputStream,
        status: Int,
        contentType: String,
        data: ByteArray,
    ) {
        val header = buildString {
            append("HTTP/1.1 ").append(status).append(' ').append(reasonPhrase(status)).append("\r\n")
            append("Content-Type: ").append(contentType).append("\r\n")
            append("Content-Length: ").append(data.size).append("\r\n")
            append("Cache-Control: no-store\r\n")
            append("Connection: close\r\n")
            append("\r\n")
        }
        output.write(header.toByteArray(StandardCharsets.US_ASCII))
        output.write(data)
        output.flush()
    }

    private suspend fun writeSse(output: OutputStream, events: Flow<CliSseEvent>) {
        val header = buildString {
            append("HTTP/1.1 200 OK\r\n")
            append("Content-Type: text/event-stream; charset=utf-8\r\n")
            append("Cache-Control: no-cache\r\n")
            append("Connection: close\r\n")
            append("X-Accel-Buffering: no\r\n")
            append("\r\n")
        }
        output.write(header.toByteArray(StandardCharsets.US_ASCII))
        output.flush()

        val writeLock = Any()
        val heartbeat = scope.launch(Dispatchers.IO) {
            while (isActive) {
                delay(SSE_HEARTBEAT_MS)
                synchronized(writeLock) {
                    output.write(": ping\n\n".toByteArray(StandardCharsets.UTF_8))
                    output.flush()
                }
            }
        }
        try {
            events.collect { ev ->
                val frame = buildString {
                    if (!ev.id.isNullOrEmpty()) {
                        append("id: ").append(ev.id).append('\n')
                    }
                    append("event: ").append(ev.event).append('\n')
                    append("data: ").append(ev.data.toString()).append("\n\n")
                }
                synchronized(writeLock) {
                    output.write(frame.toByteArray(StandardCharsets.UTF_8))
                    output.flush()
                }
            }
        } catch (_: Exception) {
            // 客户端断开连接时静默收尾
        } finally {
            heartbeat.cancel()
        }
    }

    private fun reasonPhrase(status: Int): String = when (status) {
        200 -> "OK"
        201 -> "Created"
        400 -> "Bad Request"
        401 -> "Unauthorized"
        404 -> "Not Found"
        405 -> "Method Not Allowed"
        409 -> "Conflict"
        413 -> "Payload Too Large"
        500 -> "Internal Server Error"
        503 -> "Service Unavailable"
        else -> "Status"
    }

    private fun errorJson(code: String, message: String): JsonObject = buildJsonObject {
        put("ok", false)
        put("code", code)
        put("error", message)
    }

    private class RequestTooLargeException(message: String) : Exception(message)

    companion object {
        private const val READ_TIMEOUT_MS = 15_000
        private const val MAX_HEADERS = 64
        private const val MAX_LINE_BYTES = 16 * 1024
        private const val MAX_BODY_BYTES = 4 * 1024 * 1024
        private const val SSE_HEARTBEAT_MS = 15_000L
    }
}
