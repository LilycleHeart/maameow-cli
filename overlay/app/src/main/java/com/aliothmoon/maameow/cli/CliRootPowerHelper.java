package com.aliothmoon.maameow.cli;

import android.os.Build;
import android.os.IBinder;
import android.os.SystemClock;

import androidx.annotation.Keep;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStreamReader;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.Locale;
import java.util.Properties;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 极轻量 Root 电源与息屏满帧守护入口（由 CliHeadlessWakeGuard 通过 app_process 启动，运行于 uid=0）。
 *
 * 核心能力（完全不依赖上游内部类，仅反射标准 Android Framework IPowerManager）：
 *   1. 长时防息屏失活：在 uid=0 下每 intervalMs（默认 3500ms）调用
 *      IPowerManager.userActivity(0, uptimeMillis, 0, 0)，持续重置 HyperOS 10 秒锁屏超时，
 *      同时不触发 Display OFF->ON 切换，配合 SurfaceControl POWER_MODE_OFF 维持物理屏幕全黑；
 *   2. 息屏满帧护航（解决高刷屏硬件断电时虚拟屏帧率腰斩到 30 FPS 的问题）：
 *      高刷（120Hz）小米机型在硬件断电（powerMode=Off）时 SurfaceFlinger 退回 60Hz SyntheticVSync，
 *      但仍按 120Hz->60Hz 的 2:1 分频送帧导致 60Hz 游戏掉到 30 FPS。
 *      收到 "fps60" 后，将原 miui_refresh_rate 持久化备份至临时文件并临时切为 60，虚拟屏游戏立刻回满 60 FPS；
 *      收到 "restore_rr" / "quit" / stdin EOF / JVM 关闭钩子时自动还原原刷新率并删备份，绝不留脏状态；
 *   3. 支持 stdin 命令：wake（小米带跳过距离传感器白名单）/ poke / fps60 / restore_rr / quit；
 *   4. 监听 stdin EOF（父进程退出或主动关闭写端）瞬间还原刷新率并自毁，绝不残留孤儿进程。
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

    private static final File RR_BACKUP_FILE = new File("/data/local/tmp/maameow_cli_rr_backup.properties");
    private static final String KEY_MIUI_RR = "miui_refresh_rate";
    private static final String KEY_USER_RR = "user_refresh_rate";

    private final Object powerManager;
    private final Method userActivityMethod;
    private final boolean userActivityHasDisplayId;
    private final Method isInteractiveMethod;
    private final boolean isInteractiveHasDisplayId;
    private final Method wakeUpMethod;
    private final int wakeUpStyle; // 0: (long,int,String,String), 1: (long,String,String), 2: (long)

    private final Object rrLock = new Object();
    private volatile boolean refreshRateOverridden = false;
    private String savedMiuiRr = null;
    private String savedUserRr = null;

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

    private static String execReadLine(String... cmd) {
        Process p = null;
        try {
            p = new ProcessBuilder(cmd).redirectErrorStream(true).start();
            StringBuilder out = new StringBuilder();
            try (BufferedReader br = new BufferedReader(new InputStreamReader(p.getInputStream()))) {
                String line;
                while ((line = br.readLine()) != null) {
                    if (out.length() == 0) {
                        out.append(line.trim());
                    }
                }
            }
            if (!p.waitFor(3, TimeUnit.SECONDS)) {
                p.destroyForcibly();
                return null;
            }
            return out.toString();
        } catch (Throwable t) {
            System.err.println("ERR exec: " + t);
            return null;
        } finally {
            if (p != null) {
                try {
                    p.destroy();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private static int parsePositiveInt(String raw) {
        if (raw == null) return -1;
        String s = raw.trim();
        if (s.isEmpty() || "null".equalsIgnoreCase(s)) return -1;
        try {
            return (int) Math.round(Double.parseDouble(s));
        } catch (NumberFormatException ignored) {
            return -1;
        }
    }

    private static Properties readBackupFile() {
        if (!RR_BACKUP_FILE.isFile()) return null;
        Properties props = new Properties();
        try (FileInputStream fis = new FileInputStream(RR_BACKUP_FILE)) {
            props.load(fis);
            return props;
        } catch (Throwable t) {
            System.err.println("ERR readBackup: " + t);
            return null;
        }
    }

    private static void writeBackupFile(String miuiRr, String userRr) {
        Properties props = new Properties();
        if (miuiRr != null) props.setProperty(KEY_MIUI_RR, miuiRr);
        if (userRr != null) props.setProperty(KEY_USER_RR, userRr);
        try (FileOutputStream fos = new FileOutputStream(RR_BACKUP_FILE)) {
            props.store(fos, "maameow-cli temporary refresh rate backup");
        } catch (Throwable t) {
            System.err.println("ERR writeBackup: " + t);
        }
    }

    private static void deleteBackupFile() {
        try {
            if (RR_BACKUP_FILE.exists()) {
                RR_BACKUP_FILE.delete();
            }
        } catch (Throwable ignored) {
        }
    }

    /**
     * 息屏硬件断电期间将小米高刷主屏临时切为 60Hz，避免 120Hz->60Hz SyntheticVSync 2:1 分频导致虚拟屏游戏掉至 30 FPS。
     * 若本就是 60Hz 或非小米设备则跳过；重复调用不会覆盖原始备份值。
     */
    private boolean enableRefreshRate60() {
        if (!isXiaomiDevice()) return false;
        synchronized (rrLock) {
            // 若已有上次异常退出留下的备份文件，沿用其原值，绝不把原值覆盖成 60
            Properties existing = readBackupFile();
            if (savedMiuiRr == null && existing != null) {
                savedMiuiRr = existing.getProperty(KEY_MIUI_RR);
                savedUserRr = existing.getProperty(KEY_USER_RR);
            }
            if (savedMiuiRr == null) {
                String curMiui = execReadLine("settings", "get", "secure", KEY_MIUI_RR);
                String curUser = execReadLine("settings", "get", "system", KEY_USER_RR);
                int miuiHz = parsePositiveInt(curMiui);
                int userHz = parsePositiveInt(curUser);
                if (miuiHz <= 60 && userHz <= 60) {
                    return false;
                }
                savedMiuiRr = (curMiui != null ? curMiui.trim() : "");
                savedUserRr = (curUser != null ? curUser.trim() : "");
                writeBackupFile(savedMiuiRr, savedUserRr);
            }

            boolean applied = false;
            if (parsePositiveInt(savedMiuiRr) > 60) {
                execReadLine("settings", "put", "secure", KEY_MIUI_RR, "60");
                applied = true;
            }
            if (parsePositiveInt(savedUserRr) > 60) {
                execReadLine("settings", "put", "system", KEY_USER_RR, "60");
                applied = true;
            }
            if (applied) {
                refreshRateOverridden = true;
            }
            return applied;
        }
    }

    /** 恢复原始刷新率并清理持久化备份（幂等，在正常退出、用户解锁、父进程崩溃 EOF 与 JVM ShutdownHook 均会调用）。 */
    private void restoreRefreshRate() {
        synchronized (rrLock) {
            String origMiui = savedMiuiRr;
            String origUser = savedUserRr;
            if (origMiui == null && origUser == null) {
                Properties backup = readBackupFile();
                if (backup != null) {
                    origMiui = backup.getProperty(KEY_MIUI_RR);
                    origUser = backup.getProperty(KEY_USER_RR);
                }
            }
            if (!refreshRateOverridden && origMiui == null && origUser == null) {
                return;
            }
            try {
                if (parsePositiveInt(origMiui) > 60) {
                    execReadLine("settings", "put", "secure", KEY_MIUI_RR, origMiui.trim());
                }
                if (parsePositiveInt(origUser) > 60) {
                    execReadLine("settings", "put", "system", KEY_USER_RR, origUser.trim());
                }
            } finally {
                refreshRateOverridden = false;
                savedMiuiRr = null;
                savedUserRr = null;
                deleteBackupFile();
            }
        }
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
        // 支持一次性恢复调用：CliRootPowerHelper --restore-only（用于开机或异常崩溃兜底）
        if (args != null && args.length > 0 && "--restore-only".equals(args[0].trim())) {
            try {
                Properties backup = readBackupFile();
                if (backup != null) {
                    String origMiui = backup.getProperty(KEY_MIUI_RR);
                    String origUser = backup.getProperty(KEY_USER_RR);
                    if (parsePositiveInt(origMiui) > 60) {
                        execReadLine("settings", "put", "secure", KEY_MIUI_RR, origMiui.trim());
                    }
                    if (parsePositiveInt(origUser) > 60) {
                        execReadLine("settings", "put", "system", KEY_USER_RR, origUser.trim());
                    }
                    deleteBackupFile();
                }
            } catch (Throwable ignored) {
            }
            System.exit(0);
            return;
        }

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

        Runtime.getRuntime().addShutdownHook(new Thread(helper::restoreRefreshRate, "cli-rr-restore-hook"));

        final AtomicBoolean running = new AtomicBoolean(true);
        final Thread mainThread = Thread.currentThread();

        // 监听父进程 stdin：收到命令即时响应；收到 EOF（父进程退出或关闭管道）立刻还原刷新率并自毁
        Thread cmdThread = new Thread(() -> {
            try (BufferedReader reader = new BufferedReader(new InputStreamReader(System.in))) {
                String line;
                while (running.get() && (line = reader.readLine()) != null) {
                    String cmd = line.trim().toLowerCase(Locale.ROOT);
                    if ("quit".equals(cmd) || "stop".equals(cmd)) {
                        helper.restoreRefreshRate();
                        System.out.println("OK quit");
                        System.out.flush();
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
                    } else if ("fps60".equals(cmd)) {
                        boolean ok = helper.enableRefreshRate60();
                        System.out.println(ok ? "OK fps60" : "SKIP fps60");
                        System.out.flush();
                    } else if ("restore_rr".equals(cmd)) {
                        helper.restoreRefreshRate();
                        System.out.println("OK restore_rr");
                        System.out.flush();
                    }
                }
            } catch (Throwable ignored) {
            } finally {
                helper.restoreRefreshRate();
                running.set(false);
                mainThread.interrupt();
            }
        }, "cli-root-power-stdin");
        cmdThread.setDaemon(true);
        cmdThread.start();

        System.out.println("READY");
        System.out.flush();

        long deadline = SystemClock.elapsedRealtime() + MAX_LIFETIME_MS;
        try {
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
        } finally {
            helper.restoreRefreshRate();
        }
        System.exit(0);
    }
}
