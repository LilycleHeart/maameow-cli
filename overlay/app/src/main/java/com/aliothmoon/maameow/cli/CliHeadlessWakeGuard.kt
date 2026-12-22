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
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 息屏后台无解锁硬件关屏保活守卫（针对 Android 14/15，特别是 HyperOS API 35）。
 *
 * 根因：
 *   当系统处于深度休眠（mWakefulness=Asleep）时，InputDispatcher 处于 Interactive=false，
 *   Android 15 (API 35 < API 36) 无法对独立显示组单独 wakeDisplay，导致后台虚拟屏 MAA_VD
 *   收不到任何点击/按键事件。
 *
 * 解决机制（完全不解锁用户锁屏密码，物理屏全黑，结束自动回休眠）：
 *   1. 若系统已亮屏且非本守卫接管，完全不介入；
 *   2. 若系统息屏（!isInteractive）：
 *      - 获取 SCREEN_BRIGHT_WAKE_LOCK | ACQUIRE_CAUSES_WAKEUP（60s 分段续租）唤醒系统；
 *      - 若 OEM 拦截后台 WakeLock 唤醒且当前为 ROOT 后端，兜底通过 `su -c input keyevent KEYCODE_WAKEUP` 唤醒；
 *      - 不调用 dismissKeyguard，锁屏保持锁定，保护隐私；
 *      - 系统进入 Interactive=true 后，立刻通过 MAA-Meow 原生 ScreenPowerController.powerOff()
 *        硬件断电关闭物理屏幕面板（SurfaceControl POWER_MODE_OFF + RecoveryJournal 兜底）；
 *   3. 任务期间持续巡检：
 *      - 若检测到用户主动解锁手机（!isKeyguardLocked），立刻亮屏并交还控制权，任务结束不再熄屏；
 *      - 若被锁屏短超时睡回 Asleep，无缝重新唤醒并瞬间硬件关屏；
 *   4. 任务结束回到 IDLE（或单次输入 18s 空闲）后，释放 WakeLock 并调用原生
 *      WakeUnlockEngine.lockAndSleep() 使手机彻底回到深度休眠。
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
    private var keepAliveJob: Job? = null

    @Volatile
    private var deferredSleepJob: Job? = null

    @Volatile
    private var taskActive = false

    fun isScreenInteractive(): Boolean = runCatching { powerManager?.isInteractive ?: true }.getOrDefault(true)

    fun isKeyguardLocked(): Boolean = runCatching { keyguardManager?.isKeyguardLocked ?: false }.getOrDefault(false)

    fun isManaged(): Boolean = managedSession.get()

    /** 启动一次后台任务前调用：确保 InputDispatcher Interactive=true 且息屏态硬件关屏 */
    suspend fun ensureInteractiveForTask(): JsonObject = ensureInteractiveInternal(forTask = true)

    /** 单独注入触控/按键前调用：唤醒+硬件关屏，18 秒无后续操作自动睡回休眠 */
    suspend fun ensureInteractiveForInput(): JsonObject = ensureInteractiveInternal(forTask = false)

    /** 若任务最终未能成功启动，立刻收尾恢复息屏，避免遗留 WakeLock */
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
                }
            }

            managedSession.set(true)
            userUnlockedMidRun.set(false)

            val wakeResult = if (!wasInteractive) {
                wakeAndPowerOffPanelLocked()
            } else {
                // 已在 CLI 接管态：续租 WakeLock 并确认面板维持断电
                acquireScreenWakeLockLocked()
                val panelOff = ensurePanelOffLocked()
                WakeStepResult(interactive = isScreenInteractive(), panelOff = panelOff, method = "reused")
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
                put("method", wakeResult.method)
            }
        }
    }

    private data class WakeStepResult(
        val interactive: Boolean,
        val panelOff: Boolean,
        val method: String,
    )

    private suspend fun wakeAndPowerOffPanelLocked(): WakeStepResult {
        var method = "wakelock"
        acquireScreenWakeLockLocked()

        var interactive = pollUntil(timeoutMs = 500L, stepMs = 50L) { isScreenInteractive() }
        if (!interactive && canUseRootWakeFallback()) {
            method = "su_wakeup"
            triggerSuWakeup()
            interactive = pollUntil(timeoutMs = 1_500L, stepMs = 50L) { isScreenInteractive() }
            if (interactive) {
                // 系统已唤醒后再补抓一次 WakeLock 防止 10s 锁屏超时立刻回睡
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
        // 锁屏动画可能晚 200~300ms 重刷一次亮度/面板状态，补关一次确保物理全黑
        scope.launch {
            delay(350L)
            mutex.withLock {
                if (managedSession.get() && !userUnlockedMidRun.get() && isKeyguardLocked() && isScreenInteractive()) {
                    ensurePanelOffLocked()
                }
            }
        }
        Timber.i(
            "CliHeadlessWakeGuard: woke without unlock (method=%s, interactive=%s, keyguardLocked=%s, panelOff=%s)",
            method,
            interactive,
            isKeyguardLocked(),
            panelOff,
        )
        return WakeStepResult(interactive = interactive, panelOff = panelOff, method = method)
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

                    // 用户自己解锁手机了 -> 立刻亮屏交还手机，后续不再自动熄屏
                    if (!isKeyguardLocked()) {
                        Timber.i("CliHeadlessWakeGuard: user unlocked device mid-run, yielding screen control")
                        userUnlockedMidRun.set(true)
                        managedSession.set(false)
                        deferredSleepJob?.cancel()
                        deferredSleepJob = null
                        releaseScreenWakeLockLocked()
                        withContext(Dispatchers.IO) {
                            runCatching { RemoteServiceManager.getInstanceOrNull()?.setDisplayPower(true) }
                        }
                        return@withLock false
                    }

                    // 锁屏短超时把系统睡回去时，无缝重新唤醒并硬件关屏
                    if (!isScreenInteractive()) {
                        Timber.i("CliHeadlessWakeGuard: system fell asleep during managed run, re-waking with panel off")
                        wakeAndPowerOffPanelLocked()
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
        const val KEEPALIVE_POLL_MS = 5_000L
        const val TASK_END_SLEEP_DELAY_MS = 3_000L
        const val INPUT_IDLE_SLEEP_MS = 18_000L
    }
}
