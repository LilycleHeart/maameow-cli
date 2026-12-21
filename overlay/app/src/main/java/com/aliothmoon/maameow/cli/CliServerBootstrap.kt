package com.aliothmoon.maameow.cli

import android.app.Application
import com.aliothmoon.maameow.data.config.MaaPathConfig
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.koin.core.context.GlobalContext
import timber.log.Timber
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 上游 MaaApplication.kt 唯一需要挂载的 1 行入口。
 *
 * 所有启动异常均被捕获记录，绝不影响原 App 正常启动与运行。
 */
object CliServerBootstrap {
    private val started = AtomicBoolean(false)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    @Volatile
    private var server: CliHttpServer? = null

    fun start(application: Application) {
        if (!started.compareAndSet(false, true)) return
        scope.launch {
            runCatching {
                val pathConfig = GlobalContext.get().get<MaaPathConfig>()
                val config = CliConfig.loadOrCreate(application.applicationContext, pathConfig)
                if (!config.enabled) {
                    Timber.i("CliServerBootstrap: disabled by %s", config.configFile.absolutePath)
                    return@runCatching
                }
                val adapter = MeowAdapter(application.applicationContext)
                val router = CliRouter(adapter)
                val http = CliHttpServer(config, router, scope)
                server = http
                http.start()
            }.onFailure {
                started.set(false)
                Timber.e(it, "CliServerBootstrap: failed to start CLI server")
            }
        }
    }

    fun stop() {
        server?.stop()
        server = null
        started.set(false)
    }
}
