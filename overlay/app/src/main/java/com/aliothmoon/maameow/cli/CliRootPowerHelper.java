package com.aliothmoon.maameow.cli;

import android.os.Build;
import android.os.IBinder;
import android.os.SystemClock;

import androidx.annotation.Keep;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 极轻量 Root 电源保活守护入口（由 CliHeadlessWakeGuard 通过 app_process 启动，运行于 uid=0）。
 *
 * 根因：
 *   Android 15 / HyperOS 在锁屏态会在 7 秒后把后台普通 App（非 Top Activity）持有的
 *   SCREEN_BRIGHT_WAKE_LOCK 强制标为 DISABLED，导致 10 秒锁屏超时后系统掉入 DIM / Asleep，
 *   InputDispatcher 进入 Interactive=false，后台虚拟屏 MAA_VD 的触控与滑屏被吞。
 *
 * 机制（完全不依赖上游内部类，仅反射标准 Android Framework IPowerManager）：
 *   1. 在 uid=0 下每 intervalMs（默认 3500ms）调用 IPowerManager.userActivity(0, uptimeMillis, 0, 0)，
 *      持续重置主屏电源组计时器，保持 mWakefulness=Awake 与 InputDispatcher Interactive=true，
 *      同时不触发 Display OFF->ON 切换，配合 SurfaceControl POWER_MODE_OFF 维持物理屏幕全黑；
 *   2. 支持 stdin 命令：wake（支持小米跳过距离传感器白名单唤醒）/ poke / quit；
 *   3. 监听 stdin EOF（父进程退出或主动关闭写端）瞬间自动退出，绝不残留孤儿进程。
 */
@Keep
public final class CliRootPowerHelper {

    private static final int DISPLAY_DEFAULT = 0;
    private static final int USER_ACTIVITY_EVENT_OTHER = 0;
    private static final int WAKE_REASON_APPLICATION = 2;
    private static final long DEFAULT_INTERVAL_MS = 3_500L;
    private static final long MIN_INTERVAL_MS = 1_000L;
    private static final long MAX_INTERVAL_MS = 15_000L;
    private static final long MAX_LIFETIME_MS = 12L * 60L * 60L * 1000L;
    private static final String XIAOMI_SKIP_PROXIMITY_DETAILS = "android.policy:FINGERPRINT";
    private static final String DEFAULT_WAKE_DETAILS = "maameow:cli_wake";

    private final Object powerManager;
    private final Method userActivityMethod;
    private final boolean userActivityHasDisplayId;
    private final Method isInteractiveMethod;
    private final boolean isInteractiveHasDisplayId;
    private final Method wakeUpMethod;
    private final int wakeUpStyle; // 0: (long,int,String,String), 1: (long,String,String), 2: (long)

    private CliRootPowerHelper(Object powerManager) throws ReflectiveOperationException {
        this.powerManager = powerManager;
        Class<?> cls = powerManager.getClass();

        Method ua = null;
        boolean uaWithDisplay = false;
        if (Build.VERSION.SDK_INT >= 31) {
            try {
                ua = cls.getMethod("userActivity", int.class, long.class, int.class, int.class);
                uaWithDisplay = true;
            } catch (NoSuchMethodException ignored) {
            }
        }
        if (ua == null) {
            ua = cls.getMethod("userActivity", long.class, int.class, int.class);
            uaWithDisplay = false;
        }
        this.userActivityMethod = ua;
        this.userActivityHasDisplayId = uaWithDisplay;

        Method inter = null;
        boolean interWithDisplay = false;
        if (Build.VERSION.SDK_INT >= 34) {
            try {
                inter = cls.getMethod("isDisplayInteractive", int.class);
                interWithDisplay = true;
            } catch (NoSuchMethodException ignored) {
            }
        }
        if (inter == null) {
            try {
                inter = cls.getMethod("isInteractive");
                interWithDisplay = false;
            } catch (NoSuchMethodException ignored) {
            }
        }
        this.isInteractiveMethod = inter;
        this.isInteractiveHasDisplayId = interWithDisplay;

        Method wu = null;
        int style = -1;
        try {
            wu = cls.getMethod("wakeUp", long.class, int.class, String.class, String.class);
            style = 0;
        } catch (NoSuchMethodException ignored) {
        }
        if (wu == null) {
            try {
                wu = cls.getMethod("wakeUp", long.class, String.class, String.class);
                style = 1;
            } catch (NoSuchMethodException ignored) {
            }
        }
        if (wu == null) {
            try {
                wu = cls.getMethod("wakeUp", long.class);
                style = 2;
            } catch (NoSuchMethodException ignored) {
            }
        }
        this.wakeUpMethod = wu;
        this.wakeUpStyle = style;
    }

    private static Object resolvePowerManager() throws ReflectiveOperationException {
        Class<?> smClass = Class.forName("android.os.ServiceManager");
        Method getService = smClass.getMethod("getService", String.class);
        IBinder binder = (IBinder) getService.invoke(null, "power");
        if (binder == null) {
            throw new IllegalStateException("ServiceManager.getService(\"power\") returned null");
        }
        Class<?> stubClass = Class.forName("android.os.IPowerManager$Stub");
        Method asInterface = stubClass.getMethod("asInterface", IBinder.class);
        Object pm = asInterface.invoke(null, binder);
        if (pm == null) {
            throw new IllegalStateException("IPowerManager.Stub.asInterface returned null");
        }
        return pm;
    }

    private static boolean isClientProviderError(Throwable cause) {
        for (Throwable t = cause; t != null; t = t.getCause()) {
            if (t instanceof AbstractMethodError) {
                return true;
            }
        }
        return false;
    }

    private static boolean isXiaomiDevice() {
        String m = (Build.MANUFACTURER != null ? Build.MANUFACTURER : "").toLowerCase(Locale.ROOT);
        String b = (Build.BRAND != null ? Build.BRAND : "").toLowerCase(Locale.ROOT);
        return m.contains("xiaomi") || b.contains("xiaomi") || b.contains("redmi") || b.contains("poco");
    }

    private boolean isPrimaryInteractive() {
        if (isInteractiveMethod == null) return true;
        try {
            Object res = isInteractiveHasDisplayId
                    ? isInteractiveMethod.invoke(powerManager, DISPLAY_DEFAULT)
                    : isInteractiveMethod.invoke(powerManager);
            return Boolean.TRUE.equals(res);
        } catch (Throwable ignored) {
            return true;
        }
    }

    private boolean pokePrimary() {
        long now = SystemClock.uptimeMillis();
        try {
            if (userActivityHasDisplayId) {
                userActivityMethod.invoke(powerManager, DISPLAY_DEFAULT, now, USER_ACTIVITY_EVENT_OTHER, 0);
            } else {
                userActivityMethod.invoke(powerManager, now, USER_ACTIVITY_EVENT_OTHER, 0);
            }
            return true;
        } catch (InvocationTargetException e) {
            if (isClientProviderError(e.getCause())) {
                return true;
            }
            System.err.println("ERR poke: " + e.getCause());
            return false;
        } catch (Throwable t) {
            System.err.println("ERR poke: " + t);
            return false;
        }
    }

    private boolean wakeUpPrimary() {
        if (wakeUpMethod == null) return false;
        long now = SystemClock.uptimeMillis();
        String details = isXiaomiDevice() ? XIAOMI_SKIP_PROXIMITY_DETAILS : DEFAULT_WAKE_DETAILS;
        try {
            switch (wakeUpStyle) {
                case 0:
                    wakeUpMethod.invoke(powerManager, now, WAKE_REASON_APPLICATION, details, "com.android.shell");
                    return true;
                case 1:
                    wakeUpMethod.invoke(powerManager, now, details, "com.android.shell");
                    return true;
                case 2:
                    wakeUpMethod.invoke(powerManager, now);
                    return true;
                default:
                    return false;
            }
        } catch (InvocationTargetException e) {
            if (isClientProviderError(e.getCause())) {
                return true;
            }
            System.err.println("ERR wake: " + e.getCause());
            return false;
        } catch (Throwable t) {
            System.err.println("ERR wake: " + t);
            return false;
        }
    }

    @Keep
    public static void main(String[] args) {
        long intervalMs = DEFAULT_INTERVAL_MS;
        if (args != null && args.length > 0) {
            try {
                long parsed = Long.parseLong(args[0].trim());
                intervalMs = Math.max(MIN_INTERVAL_MS, Math.min(MAX_INTERVAL_MS, parsed));
            } catch (NumberFormatException ignored) {
            }
        }

        final CliRootPowerHelper helper;
        try {
            helper = new CliRootPowerHelper(resolvePowerManager());
        } catch (Throwable t) {
            System.err.println("FATAL init: " + t);
            System.exit(2);
            return;
        }

        final AtomicBoolean running = new AtomicBoolean(true);
        final Thread mainThread = Thread.currentThread();

        // 监听父进程 stdin：收到命令即时响应；收到 EOF（父进程退出或关闭管道）立刻自毁
        Thread cmdThread = new Thread(() -> {
            try (BufferedReader reader = new BufferedReader(new InputStreamReader(System.in))) {
                String line;
                while (running.get() && (line = reader.readLine()) != null) {
                    String cmd = line.trim().toLowerCase(Locale.ROOT);
                    if ("quit".equals(cmd) || "stop".equals(cmd)) {
                        break;
                    } else if ("poke".equals(cmd)) {
                        boolean ok = helper.pokePrimary();
                        System.out.println(ok ? "OK poke" : "FAIL poke");
                        System.out.flush();
                    } else if ("wake".equals(cmd)) {
                        boolean ok = helper.wakeUpPrimary();
                        if (ok) {
                            helper.pokePrimary();
                        }
                        System.out.println(ok ? "OK wake" : "FAIL wake");
                        System.out.flush();
                    }
                }
            } catch (Throwable ignored) {
            } finally {
                running.set(false);
                mainThread.interrupt();
            }
        }, "cli-root-power-stdin");
        cmdThread.setDaemon(true);
        cmdThread.start();

        System.out.println("READY");
        System.out.flush();

        long deadline = SystemClock.elapsedRealtime() + MAX_LIFETIME_MS;
        while (running.get() && SystemClock.elapsedRealtime() < deadline) {
            if (helper.isPrimaryInteractive()) {
                helper.pokePrimary();
            }
            try {
                Thread.sleep(intervalMs);
            } catch (InterruptedException e) {
                if (!running.get()) {
                    break;
                }
            }
        }
        System.exit(0);
    }
}
