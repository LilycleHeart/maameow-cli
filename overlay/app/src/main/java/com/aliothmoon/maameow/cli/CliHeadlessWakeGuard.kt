package com.aliothmoon.maameow.cli

import android.app.KeyguardManager
import android.content.Context
import android.hardware.display.DisplayManager
import android.os.PowerManager
import android.os.SystemClock
import android.view.Display
import com.aliothmoon.maameow.data.preferences.AppSettingsManager
import com.aliothmoon.maameow.domain.models.RemoteBackend
import com.aliothmoon.maameow.domain.models.RunMode
import com.aliothmoon.maameow.domain.service.MaaCompositionService
import com.aliothmoon.maameow.domain.service.ScreenPowerController
import com.aliothmoon.maameow.domain.service.WakeUnlockEngine
import com.aliothmoon.maameow.domain.state.isIdle
import com.aliothmoon.maameow.manager.RemoteServiceManager
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import timber.log.Timber
import java.io.BufferedReader
import java.io.BufferedWriter
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 息屏后台无解锁硬件关屏保活守卫（针对 Android 14/15，特别是 HyperOS API 35）。
 *
 * 根因与机制：
 *   1. 手机处于深度休眠（mWakefulness=Asleep）时，InputDispatcher 为 Interactive=false，
 *      Android 15 (API 35 < API 36) 无法对独立显示组 MAA_VD 单独 wakeDisplay，导致触控被吞；
 *   2. 更关键的是：HyperOS 锁屏态会在 7 秒后把后台普通 App 持有的 SCREEN_BRIGHT_WAKE_LOCK
 *      强制标记为 DISABLED，随后触发 10 秒锁屏超时掉回 DIM / Asleep；
 *   3. 解决方案（完全不解锁用户锁屏密码，物理面板 0 发光全黑，结束自动回休眠）：
 *      - ROOT 模式下，在息屏任务期间启动单个极轻量守护进程 [CliRootPowerHelper]（app_process，uid=0），
 *        直接通过 IPowerManager.wakeUp（小米带跳过距离传感器防误触标识）唤醒系统，并每 3.5 秒调用
 *        IPowerManager.userActivity(0, uptimeMillis, 0, 0) 持续重置锁屏超时倒计时；
 *      - 系统进入 Interactive=true 后，立刻调用 MAA-Meow 原生 [ScreenPowerController.powerOff]
 *        对物理屏幕硬件断电（SurfaceControl POWER_MODE_OFF + RecoveryJournal 兜底）；
 *        因为 userActivity(0) 不触发 Display OFF->ON 切换，物理面板全程维持 powerMode=Off；
 *      - 若检测到用户主动解锁手机（!isKeyguardLocked），立刻停止保活、亮屏并交还控制权；
 *      - 任务结束回到 IDLE（或单次输入 18s 空闲）后，立刻关闭 [CliRootPowerHelper]（stdin EOF 自动退出），
 *        释放 WakeLock，并调用原生 [WakeUnlockEngine.lockAndSleep] 使手机彻底回到深度休眠。
 */
internal class CliHeadlessWakeGuard(
    private val context: Context,
    private val appSettingsProvider: () -> AppSettingsManager,
    private val compositionServiceProvider: () -> MaaCompositionService,
    private val screenPowerProvider: () -> ScreenPowerController,
    private val wakeUnlockEngineProvider: () -> WakeUnlockEngine,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mutex = Mutex()

    private val powerManager: PowerManager? by lazy {
        context.applicationContext.getSystemService(PowerManager::class.java)
    }
    private val keyguardManager: KeyguardManager? by lazy {
        context.applicationContext.getSystemService(KeyguardManager::class.java)
    }
    private val displayManager: DisplayManager? by lazy {
        context.applicationContext.getSystemService(DisplayManager::class.java)
    }

    private val observing = AtomicBoolean(false)
    private val managedSession = AtomicBoolean(false)
    private val userUnlockedMidRun = AtomicBoolean(false)

    @Volatile
    private var screenWakeLock: PowerManager.WakeLock? = null

    @Volatile
    private var rootHelperProcess: Process? = null

    @Volatile
    private var rootHelperWriter: BufferedWriter? = null

    @Volatile
    private var refreshRate60Active = false

    @Volatile
    private var refreshRate60Resolved = false

    @Volatile
    private var keepAliveJob: Job? = null

    @Volatile
    private var deferredSleepJob: Job? = null

    @Volatile
    private var taskActive = false

    fun isScreenInteractive(): Boolean = runCatching { powerManager?.isInteractive ?: true }.getOrDefault(true)

    fun isKeyguardLocked(): Boolean = runCatching { keyguardManager?.isKeyguardLocked ?: false }.getOrDefault(false)

    fun isManaged(): Boolean = managedSession.get()

    fun isRootKeepAliveRunning(): Boolean = runCatching { rootHelperProcess?.isAlive == true }.getOrDefault(false)

    fun isRefreshRate60Active(): Boolean = refreshRate60Active && isRootKeepAliveRunning()

    /** 启动一次后台任务前调用：确保 InputDispatcher Interactive=true 且息屏态硬件关屏长时保活 */
    suspend fun ensureInteractiveForTask(): JsonObject = ensureInteractiveInternal(forTask = true)

    /** 单独注入触控/按键前调用：唤醒+硬件关屏，18 秒无后续操作自动睡回休眠 */
    suspend fun ensureInteractiveForInput(): JsonObject = ensureInteractiveInternal(forTask = false)

    /** 若任务最终未能成功启动，立刻收尾恢复息屏，避免遗留保活进程或 WakeLock */
    fun onTaskStartFailed() {
        scope.launch {
            mutex.withLock {
                taskActive = false
                if (managedSession.get() && compositionServiceProvider().state.value.isIdle) {
                    scheduleDeferredSleepLocked(delayMs = 500L, reason = "task_start_failed")
                }
            }
        }
    }

    /** 手动 stop() 时若本轮由守卫接管，尽快释放并恢复息屏 */
    fun onStopRequested() {
        scope.launch {
            mutex.withLock {
                taskActive = false
                if (managedSession.get() && compositionServiceProvider().state.value.isIdle) {
                    scheduleDeferredSleepLocked(delayMs = 2_000L, reason = "stop_requested")
                }
            }
        }
    }

    private suspend fun ensureInteractiveInternal(forTask: Boolean): JsonObject {
        ensureStateObserverStarted()
        val runMode = runCatching { appSettingsProvider().runMode.value }.getOrDefault(RunMode.BACKGROUND)
        if (runMode != RunMode.BACKGROUND) {
            return buildJsonObject {
                put("managed", false)
                put("skipped", "foreground_mode")
                put("interactive", isScreenInteractive())
                put("keyguardLocked", isKeyguardLocked())
                put("rootKeepAlive", false)
            }
        }

        return mutex.withLock {
            deferredSleepJob?.cancel()
            deferredSleepJob = null
            if (forTask) {
                taskActive = true
            }

            val wasInteractive = isScreenInteractive()
            val alreadyManaged = managedSession.get()
            if (wasInteractive && !alreadyManaged) {
                // 用户当前亮屏在使用手机，完全不介入
                return@withLock buildJsonObject {
                    put("managed", false)
                    put("wasAsleep", false)
                    put("interactive", true)
                    put("keyguardLocked", isKeyguardLocked())
                    put("panelOff", false)
                    put("rootKeepAlive", false)
                }
            }

            managedSession.set(true)
            userUnlockedMidRun.set(false)

            val rootAlive = if (canUseRootWakeFallback()) ensureRootHelperStartedLocked() else false

            val wakeResult = if (!wasInteractive) {
                wakeAndPowerOffPanelLocked(rootHelperReady = rootAlive)
            } else {
                // 已在 CLI 接管态：刷新主屏 userActivity、续租 WakeLock 并确认面板维持断电
                if (rootAlive) {
                    sendRootHelperCommandLocked("poke")
                }
                acquireScreenWakeLockLocked()
                val panelOff = ensurePanelOffLocked()
                WakeStepResult(interactive = isScreenInteractive(), panelOff = panelOff, method = "reused")
            }

            // 息屏硬件断电下临时将小米高刷主屏切至 60Hz，防止 SyntheticVSync 2:1 分频把虚拟屏游戏压到 30 FPS
            if (rootAlive && wakeResult.panelOff && isKeyguardLocked()) {
                sendRootHelperCommandLocked("fps60")
                // 等 helper 异步回传 OK fps60 / SKIP fps60（最多 800ms，通常 <120ms）
                pollUntil(timeoutMs = 800L, stepMs = 40L) { refreshRate60Resolved }
            }

            startKeepAliveLoopLocked()
            if (!forTask && !taskActive && compositionServiceProvider().state.value.isIdle) {
                scheduleDeferredSleepLocked(delayMs = INPUT_IDLE_SLEEP_MS, reason = "input_idle")
            }

            buildJsonObject {
                put("managed", managedSession.get())
                put("wasAsleep", !wasInteractive)
                put("interactive", wakeResult.interactive)
                put("keyguardLocked", isKeyguardLocked())
                put("panelOff", wakeResult.panelOff)
                put("rootKeepAlive", isRootKeepAliveRunning())
                put("refreshRate60Active", isRefreshRate60Active())
                put("method", wakeResult.method)
            }
        }
    }

    private data class WakeStepResult(
        val interactive: Boolean,
        val panelOff: Boolean,
        val method: String,
    )

    private suspend fun wakeAndPowerOffPanelLocked(rootHelperReady: Boolean): WakeStepResult {
        var method = "wakelock"
        var interactive = false

        // 优先走 uid=0 的 IPowerManager.wakeUp（小米机型带跳过距离传感器防误触标识，息屏/倒扣均生效）
        if (rootHelperReady && sendRootHelperCommandLocked("wake")) {
            method = "root_power_helper"
            interactive = pollUntil(timeoutMs = 1_000L, stepMs = 50L) { isScreenInteractive() }
        }

        if (!interactive) {
            method = "wakelock"
            acquireScreenWakeLockLocked()
            interactive = pollUntil(timeoutMs = 500L, stepMs = 50L) { isScreenInteractive() }
        } else {
            // 同步抓一份 WakeLock 作为非 Root / 过渡兜底
            acquireScreenWakeLockLocked()
        }

        if (!interactive && canUseRootWakeFallback()) {
            method = "su_wakeup"
            triggerSuWakeup()
            interactive = pollUntil(timeoutMs = 1_500L, stepMs = 50L) { isScreenInteractive() }
            if (interactive) {
                acquireScreenWakeLockLocked()
            }
        }

        if (!interactive) {
            Timber.w("CliHeadlessWakeGuard: failed to wake system to interactive (method=%s)", method)
            return WakeStepResult(interactive = false, panelOff = false, method = method)
        }

        // 等主屏切过 OFF -> ON 过渡后再断电面板，避免被系统亮屏动作覆盖
        val displayReady = pollUntil(timeoutMs = 700L, stepMs = 40L) {
            val st = runCatching { displayManager?.getDisplay(Display.DEFAULT_DISPLAY)?.state }.getOrNull()
            st == Display.STATE_ON || st == null
        }
        if (!displayReady) {
            delay(100L)
        } else {
            delay(60L)
        }

        val panelOff = ensurePanelOffLocked()
        if (isRootKeepAliveRunning()) {
            sendRootHelperCommandLocked("poke")
        }

        // 锁屏动画可能晚 300~800ms 重刷一次面板状态，补关两次确保物理全黑
        schedulePostWakePanelOffConfirm(350L)
        schedulePostWakePanelOffConfirm(950L)

        Timber.i(
            "CliHeadlessWakeGuard: woke without unlock (method=%s, interactive=%s, keyguardLocked=%s, panelOff=%s, rootKeepAlive=%s)",
            method,
            interactive,
            isKeyguardLocked(),
            panelOff,
            isRootKeepAliveRunning(),
        )
        return WakeStepResult(interactive = interactive, panelOff = panelOff, method = method)
    }

    private fun schedulePostWakePanelOffConfirm(delayMs: Long) {
        scope.launch {
            delay(delayMs)
            mutex.withLock {
                if (managedSession.get() && !userUnlockedMidRun.get() && isKeyguardLocked() && isScreenInteractive()) {
                    ensurePanelOffLocked()
                }
            }
        }
    }

    private suspend fun ensureRootHelperStartedLocked(): Boolean = withContext(Dispatchers.IO) {
        if (rootHelperProcess?.isAlive == true && rootHelperWriter != null) {
            return@withContext true
        }
        stopRootHelperLocked()

        val apkPath = runCatching { context.applicationInfo.sourceDir }.getOrNull().orEmpty()
        if (apkPath.isBlank()) {
            Timber.w("CliHeadlessWakeGuard: sourceDir empty, cannot launch CliRootPowerHelper")
            return@withContext false
        }
        val className = CliRootPowerHelper::class.java.name
        val escapedApk = apkPath.replace("'", "'\\''")
        val cmd = "CLASSPATH='$escapedApk' app_process /system/bin $className $ROOT_POKE_INTERVAL_MS"

        runCatching {
            val proc = ProcessBuilder("su", "-c", cmd)
                .redirectErrorStream(false)
                .start()
            val writer = BufferedWriter(OutputStreamWriter(proc.outputStream))
            val reader = BufferedReader(InputStreamReader(proc.inputStream))

            // 后台消费 stderr 防止缓冲区满阻塞，同时记录异常日志
            scope.launch(Dispatchers.IO) {
                runCatching {
                    BufferedReader(InputStreamReader(proc.errorStream)).use { err ->
                        while (true) {
                            val line = err.readLine() ?: break
                            Timber.w("CliRootPowerHelper[err]: %s", line)
                        }
                    }
                }
            }

            // 等待 READY（最多 2500ms）并持续消费 stdout 防止缓冲区写满阻塞
            val ready = AtomicBoolean(false)
            refreshRate60Active = false
            refreshRate60Resolved = false
            val readyReaderJob = scope.launch(Dispatchers.IO) {
                runCatching {
                    reader.use { br ->
                        while (true) {
                            val line = br.readLine() ?: break
                            val trimmed = line.trim()
                            when {
                                trimmed == "READY" -> ready.set(true)
                                trimmed == "OK fps60" -> {
                                    refreshRate60Active = true
                                    refreshRate60Resolved = true
                                }
                                trimmed == "SKIP fps60" -> {
                                    refreshRate60Active = false
                                    refreshRate60Resolved = true
                                }
                                trimmed == "OK restore_rr" -> {
                                    refreshRate60Active = false
                                }
                                trimmed.startsWith("FAIL") -> Timber.w("CliRootPowerHelper[out]: %s", trimmed)
                            }
                        }
                    }
                }
            }

            val ok = pollUntil(timeoutMs = 2_500L, stepMs = 40L) { ready.get() || !proc.isAlive }
            if (!ok || !ready.get() || !proc.isAlive) {
                Timber.w("CliHeadlessWakeGuard: CliRootPowerHelper failed to become READY (alive=%s)", proc.isAlive)
                readyReaderJob.cancel()
                runCatching { writer.close() }
                runCatching { proc.destroyForcibly() }
                return@withContext false
            }

            rootHelperProcess = proc
            rootHelperWriter = writer
            Timber.i("CliHeadlessWakeGuard: CliRootPowerHelper READY (interval=%dms)", ROOT_POKE_INTERVAL_MS)
            true
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: launch CliRootPowerHelper failed")
            stopRootHelperLocked()
        }.getOrDefault(false)
    }

    private suspend fun sendRootHelperCommandLocked(cmd: String): Boolean = withContext(Dispatchers.IO) {
        val proc = rootHelperProcess ?: return@withContext false
        val writer = rootHelperWriter ?: return@withContext false
        if (!proc.isAlive) {
            stopRootHelperLocked()
            return@withContext false
        }
        runCatching {
            writer.write(cmd)
            writer.newLine()
            writer.flush()
            true
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: send '%s' to CliRootPowerHelper failed", cmd)
            stopRootHelperLocked()
        }.getOrDefault(false)
    }

    private fun stopRootHelperLocked() {
        val writer = rootHelperWriter
        val proc = rootHelperProcess
        rootHelperWriter = null
        rootHelperProcess = null
        refreshRate60Active = false
        refreshRate60Resolved = false
        runCatching {
            writer?.apply {
                write("restore_rr")
                newLine()
                write("quit")
                newLine()
                flush()
                close()
            }
        }
        if (proc != null) {
            runCatching {
                // 给 restore_rr 充足时间还原系统刷新率后再做强制清理兜底
                if (!proc.waitFor(2_000L, TimeUnit.MILLISECONDS)) {
                    proc.destroyForcibly()
                }
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun acquireScreenWakeLockLocked() {
        val pm = powerManager ?: return
        runCatching {
            val wl = screenWakeLock ?: pm.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP,
                WAKELOCK_TAG,
            ).apply {
                setReferenceCounted(false)
                screenWakeLock = this
            }
            wl.acquire(WAKELOCK_SLICE_MS)
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: acquire WakeLock failed")
        }
    }

    private fun releaseScreenWakeLockLocked() {
        runCatching {
            screenWakeLock?.let { if (it.isHeld) it.release() }
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: release WakeLock failed")
        }
    }

    private suspend fun ensurePanelOffLocked(): Boolean = withContext(Dispatchers.IO) {
        if (!isKeyguardLocked()) {
            return@withContext false
        }
        runCatching {
            screenPowerProvider().powerOff(ScreenPowerController.Origin.SCHEDULE)
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: powerOff failed")
        }.getOrDefault(false)
    }

    private fun canUseRootWakeFallback(): Boolean {
        val configured = runCatching { appSettingsProvider().startupBackend.value }.getOrNull()
        val connected = RemoteServiceManager.connectedBackendOrNull()
        return configured == RemoteBackend.ROOT || connected == RemoteBackend.ROOT
    }

    private suspend fun triggerSuWakeup() = withContext(Dispatchers.IO) {
        runCatching {
            val proc = ProcessBuilder("su", "-c", "input keyevent KEYCODE_WAKEUP")
                .redirectErrorStream(true)
                .start()
            if (!proc.waitFor(5, TimeUnit.SECONDS)) {
                proc.destroyForcibly()
            }
        }.onFailure {
            Timber.w(it, "CliHeadlessWakeGuard: su KEYCODE_WAKEUP fallback failed")
        }
    }

    private fun startKeepAliveLoopLocked() {
        if (keepAliveJob?.isActive == true) return
        keepAliveJob = scope.launch {
            var lastRenewMs = SystemClock.elapsedRealtime()
            while (managedSession.get()) {
                delay(KEEPALIVE_POLL_MS)
                val shouldContinue = mutex.withLock {
                    if (!managedSession.get()) return@withLock false

                    // 用户自己解锁手机了 -> 立刻停止保活并亮屏交还手机，后续不再自动熄屏
                    if (!isKeyguardLocked()) {
                        Timber.i("CliHeadlessWakeGuard: user unlocked device mid-run, yielding screen control")
                        userUnlockedMidRun.set(true)
                        managedSession.set(false)
                        deferredSleepJob?.cancel()
                        deferredSleepJob = null
                        stopRootHelperLocked()
                        releaseScreenWakeLockLocked()
                        withContext(Dispatchers.IO) {
                            runCatching { RemoteServiceManager.getInstanceOrNull()?.setDisplayPower(true) }
                        }
                        return@withLock false
                    }

                    // ROOT 模式下保持 CliRootPowerHelper 存活（每 3.5s 续命 IPowerManager.userActivity(0)）
                    val wasHelperAlive = isRootKeepAliveRunning()
                    val rootReady = if (canUseRootWakeFallback()) ensureRootHelperStartedLocked() else false
                    if (rootReady && !wasHelperAlive && isKeyguardLocked()) {
                        sendRootHelperCommandLocked("fps60")
                    }

                    // 极端情况下若系统仍被外部睡回，无缝重醒并硬件关屏
                    if (!isScreenInteractive()) {
                        Timber.i("CliHeadlessWakeGuard: system fell asleep during managed run, re-waking with panel off")
                        val rewoke = wakeAndPowerOffPanelLocked(rootHelperReady = rootReady)
                        if (rootReady && rewoke.panelOff && isKeyguardLocked()) {
                            sendRootHelperCommandLocked("fps60")
                        }
                        lastRenewMs = SystemClock.elapsedRealtime()
                    } else {
                        val now = SystemClock.elapsedRealtime()
                        if (now - lastRenewMs >= WAKELOCK_RENEW_MS) {
                            acquireScreenWakeLockLocked()
                            lastRenewMs = now
                        }
                    }
                    true
                }
                if (!shouldContinue) break
            }
        }
    }

    private fun ensureStateObserverStarted() {
        if (!observing.compareAndSet(false, true)) return
        // 启动自愈：若上次异常崩溃/断电遗留了 60Hz 刷新率备份，且当前未接管，自动还原用户原刷新率
        scope.launch(Dispatchers.IO) {
            if (!managedSession.get() && canUseRootWakeFallback()) {
                val apkPath = runCatching { context.applicationInfo.sourceDir }.getOrNull().orEmpty()
                if (apkPath.isNotBlank()) {
                    val escapedApk = apkPath.replace("'", "'\\''")
                    val className = CliRootPowerHelper::class.java.name
                    val restoreCmd =
                        "[ -f /data/local/tmp/maameow_cli_rr_backup.properties ] && CLASSPATH='$escapedApk' app_process /system/bin $className --restore-only || true"
                    runCatching {
                        val p = ProcessBuilder("su", "-c", restoreCmd).redirectErrorStream(true).start()
                        if (!p.waitFor(4, TimeUnit.SECONDS)) p.destroyForcibly()
                    }
                }
            }
        }
        scope.launch {
            val service = compositionServiceProvider()
            var prevIdle = service.state.value.isIdle
            service.state.collect { state ->
                val nowIdle = state.isIdle
                if (!prevIdle && nowIdle) {
                    mutex.withLock {
                        taskActive = false
                        if (managedSession.get() && !userUnlockedMidRun.get()) {
                            scheduleDeferredSleepLocked(delayMs = TASK_END_SLEEP_DELAY_MS, reason = "task_ended")
                        }
                    }
                } else if (!nowIdle) {
                    mutex.withLock {
                        taskActive = true
                        deferredSleepJob?.cancel()
                        deferredSleepJob = null
                    }
                }
                prevIdle = nowIdle
            }
        }
    }

    private fun scheduleDeferredSleepLocked(delayMs: Long, reason: String) {
        deferredSleepJob?.cancel()
        deferredSleepJob = scope.launch {
            delay(delayMs)
            mutex.withLock {
                if (!managedSession.get() || userUnlockedMidRun.get()) return@withLock
                if (taskActive || !compositionServiceProvider().state.value.isIdle) return@withLock
                releaseAndSleepLocked(reason)
            }
        }
    }

    private suspend fun releaseAndSleepLocked(reason: String) {
        Timber.i("CliHeadlessWakeGuard: releasing headless wake and sleeping (reason=%s)", reason)
        managedSession.set(false)
        keepAliveJob?.cancel()
        keepAliveJob = null
        deferredSleepJob = null
        stopRootHelperLocked()
        releaseScreenWakeLockLocked()

        // 仅在仍处于锁屏态时调用 lockAndSleep，绝不锁掉用户已解锁的桌面
        if (isKeyguardLocked()) {
            val res = runCatching { wakeUnlockEngineProvider().lockAndSleep() }
                .onFailure { Timber.w(it, "CliHeadlessWakeGuard: lockAndSleep failed") }
                .getOrNull()
            Timber.i("CliHeadlessWakeGuard: lockAndSleep -> %s", res)
        }
    }

    private suspend fun pollUntil(timeoutMs: Long, stepMs: Long, predicate: () -> Boolean): Boolean {
        if (predicate()) return true
        val deadline = SystemClock.elapsedRealtime() + timeoutMs
        while (SystemClock.elapsedRealtime() < deadline) {
            delay(stepMs)
            if (predicate()) return true
        }
        return predicate()
    }

    private companion object {
        const val WAKELOCK_TAG = "MaaMeow:cli_headless_wake"
        const val WAKELOCK_SLICE_MS = 60_000L
        const val WAKELOCK_RENEW_MS = 24_000L
        const val ROOT_POKE_INTERVAL_MS = 3_500L
        const val KEEPALIVE_POLL_MS = 2_500L
        const val TASK_END_SLEEP_DELAY_MS = 3_000L
        const val INPUT_IDLE_SLEEP_MS = 18_000L
    }
}
