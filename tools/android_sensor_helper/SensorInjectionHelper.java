/*
 * Standalone Android 12 sensor test driver, launched by app_process.
 * Uses SensorManager's platform DATA_INJECTION testing API; no APK, target-app
 * modifications, hooks, location, Activity or network calls.
 *
 * An independently detached process supervises the host lease AND injector
 * progress. Both cleanup paths check the unique journal and process start time.
 * Other existing SensorService modes and unfinished sessions are not adopted.
 */
import android.content.Context;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.os.SystemClock;
import android.system.Os;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.RandomAccessFile;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Properties;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class SensorInjectionHelper {
    private static final String ROOT = "/data/local/tmp/budao-sensor-injection";
    private static final String CLASS = "SensorInjectionHelper";
    private static final int PROTOCOL = 1;
    private static final long SAMPLE_NS = 20_000_000L;
    private static final long LEASE_NS = 3_000_000_000L;
    private static final long PROGRESS_NS = 2_500_000_000L;
    private static final float BASELINE_TOLERANCE = 0.35f;
    private static final Pattern MODE = Pattern.compile("(?m)^Mode[ \\t]*:[ \\t]*([A-Z_]+)(?:[ \\t]*:[ \\t]*[A-Za-z_][A-Za-z0-9_.]*)?[ \\t]*\\r?$");
    private static String token;
    private static File session;
    private static volatile boolean stopping;
    private static volatile boolean paused;
    private static volatile int cadence;
    private static final ConcurrentLinkedQueue<String[]> commands = new ConcurrentLinkedQueue<>();

    private SensorInjectionHelper() {}

    private static long now() { return SystemClock.elapsedRealtimeNanos(); }

    private static String quote(String text) {
        StringBuilder out = new StringBuilder("\"");
        for (int i = 0; i < text.length(); i++) {
            char ch = text.charAt(i);
            if (ch == '\\' || ch == '"') out.append('\\').append(ch);
            else if (ch == '\n') out.append("\\n");
            else if (ch == '\r') out.append("\\r");
            else if (ch == '\t') out.append("\\t");
            else if (ch < 32) out.append(String.format(Locale.ROOT, "\\u%04x", (int) ch));
            else out.append(ch);
        }
        return out.append('"').toString();
    }

    private static String json(String event, Object... values) {
        StringBuilder out = new StringBuilder("{\"protocol\":1,\"token\":")
                .append(quote(token)).append(",\"event\":").append(quote(event));
        for (int i = 0; i < values.length; i += 2) {
            Object value = values[i + 1];
            out.append(',').append(quote(String.valueOf(values[i]))).append(':');
            if (value instanceof Number || value instanceof Boolean) out.append(value);
            else if (value == null) out.append("null");
            else out.append(quote(String.valueOf(value)));
        }
        return out.append('}').toString();
    }

    private static synchronized void emit(String event, Object... values) {
        System.out.println(json(event, values));
        System.out.flush();
    }

    private static String describe(Throwable failure) {
        while (failure instanceof InvocationTargetException && failure.getCause() != null)
            failure = failure.getCause();
        return failure.getClass().getSimpleName() + ": " + failure.getMessage();
    }

    private static Method hidden(Class<?> owner, String name, Class<?>... parameters) throws Exception {
        Method method = owner.getDeclaredMethod(name, parameters);
        method.setAccessible(true);
        return method;
    }

    private static String read(File file) throws Exception {
        try (FileInputStream input = new FileInputStream(file)) {
            ByteArrayOutputStream result = new ByteArrayOutputStream();
            byte[] bytes = new byte[4096];
            int count;
            while ((count = input.read(bytes)) >= 0) {
                result.write(bytes, 0, count);
                if (result.size() > 2_000_000) throw new IllegalStateException("File exceeds limit");
            }
            return result.toString("UTF-8");
        }
    }

    private static void write(File file, String text) throws Exception {
        File temporary = new File(file.getPath() + ".tmp-" + android.os.Process.myPid());
        try (FileOutputStream output = new FileOutputStream(temporary)) {
            output.write(text.getBytes(StandardCharsets.UTF_8));
            output.getFD().sync();
        }
        if (!temporary.renameTo(file)) throw new IllegalStateException("Atomic write failed: " + file.getName());
    }

    private static Properties properties(File file) throws Exception {
        Properties values = new Properties();
        try (FileInputStream input = new FileInputStream(file)) { values.load(input); }
        return values;
    }

    private static void saveOwner(Properties values) throws Exception {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        values.store(bytes, "Owned Android sensor session");
        write(new File(ROOT, "owner.properties"), bytes.toString("ISO-8859-1"));
    }

    private static boolean ours(Properties values) { return token.equals(values.getProperty("token")); }

    private static String processStart(int pid) throws Exception {
        String stat = read(new File("/proc/" + pid + "/stat"));
        String[] fields = stat.substring(stat.lastIndexOf(')') + 2).trim().split("\\s+");
        return fields[19];  // Field 22, after pid and parenthesized comm.
    }

    private static boolean sameProcess(Properties owner) {
        try {
            int pid = Integer.parseInt(owner.getProperty("pid"));
            return owner.getProperty("start").equals(processStart(pid));
        } catch (Exception missing) { return false; }
    }

    private static String command(String... arguments) throws Exception {
        java.lang.Process process = new ProcessBuilder(arguments).redirectErrorStream(true).start();
        FutureTask<String> capture = new FutureTask<>(() -> {
            try (InputStream input = process.getInputStream()) {
                ByteArrayOutputStream bytes = new ByteArrayOutputStream();
                byte[] buffer = new byte[4096]; int length;
                while ((length = input.read(buffer)) >= 0) {
                    bytes.write(buffer, 0, length);
                    if (bytes.size() > 2_000_000) throw new IllegalStateException("Command output exceeds limit");
                }
                return bytes.toString("UTF-8");
            }
        });
        Thread reader = new Thread(capture, "bounded-command-output");
        reader.setDaemon(true); reader.start();
        if (!process.waitFor(2500, TimeUnit.MILLISECONDS)) {
            process.destroyForcibly();
            throw new IllegalStateException("SensorService command timed out");
        }
        String output = capture.get(300, TimeUnit.MILLISECONDS);
        if (process.exitValue() != 0) throw new IllegalStateException("SensorService command failed: " + output);
        return output;
    }

    private static String mode() throws Exception {
        Matcher match = MODE.matcher(command("/system/bin/dumpsys", "sensorservice"));
        if (!match.find()) throw new IllegalStateException("Cannot establish SensorService mode");
        return match.group(1);
    }

    private static final class API {
        final SensorManager manager;
        final Sensor sensor;
        final Method init;
        final Method inject;
        boolean initialized;
        boolean usable;

        API() throws Exception {
            if (Looper.getMainLooper() == null) Looper.prepareMainLooper();
            else if (Looper.myLooper() == null) Looper.prepare();
            Class<?> activityThreadClass = Class.forName("android.app.ActivityThread");
            Object thread = hidden(activityThreadClass, "systemMain").invoke(null);
            Context system = (Context) hidden(activityThreadClass, "getSystemContext").invoke(thread);
            Context shell = system.createPackageContext("com.android.shell", 0);
            if (!"com.android.shell".equals(shell.getPackageName())) throw new IllegalStateException("Wrong package context");
            manager = (SensorManager) shell.getSystemService(Context.SENSOR_SERVICE);
            if (manager == null) throw new IllegalStateException("No SensorManager");
            sensor = manager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
            if (sensor == null || !Boolean.TRUE.equals(hidden(Sensor.class, "isDataInjectionSupported").invoke(sensor)))
                throw new IllegalStateException("Accelerometer does not support platform DATA_INJECTION");
            init = hidden(SensorManager.class, "initDataInjection", boolean.class);
            inject = hidden(SensorManager.class, "injectSensorData", Sensor.class, float[].class, int.class, long.class);
        }

        void initialize() throws Exception {
            initialized = Boolean.TRUE.equals(init.invoke(manager, true));
            usable = initialized;
            if (!initialized) throw new IllegalStateException("initDataInjection returned false; no retry");
        }

        void inject(float[] values) throws Exception {
            boolean accepted;
            try {
                accepted = usable && Boolean.TRUE.equals(inject.invoke(manager, sensor, values,
                        SensorManager.SENSOR_STATUS_ACCURACY_HIGH, now()));
            } catch (Exception failure) {
                usable = false;
                throw failure;
            }
            if (!accepted) {
                usable = false;
                throw new IllegalStateException("injectSensorData returned false; no fallback or retry");
            }
        }

        void close() throws Exception {
            if (initialized && !Boolean.TRUE.equals(init.invoke(manager, false)))
                throw new IllegalStateException("Closing injection queue failed");
            initialized = false; usable = false;
        }

        float[] capture() throws Exception {
            HandlerThread thread = new HandlerThread("original-sensor-baseline");
            thread.start();
            final long freshAfter = now();
            final List<float[]> samples = new ArrayList<>();
            final CountDownLatch enough = new CountDownLatch(20);
            SensorEventListener listener = new SensorEventListener() {
                @Override public void onAccuracyChanged(Sensor sensor, int accuracy) {}
                @Override public void onSensorChanged(SensorEvent event) {
                    if (event.timestamp < freshAfter || event.sensor.getType() != Sensor.TYPE_ACCELEROMETER) return;
                    synchronized (samples) {
                        if (samples.size() < 20) { samples.add(event.values.clone()); enough.countDown(); }
                    }
                }
            };
            try {
                if (!manager.registerListener(listener, sensor, 10000, new Handler(thread.getLooper())))
                    throw new IllegalStateException("Cannot listen for baseline accelerometer");
                if (!enough.await(2200, TimeUnit.MILLISECONDS)) throw new IllegalStateException("No fresh accelerometer baseline");
                float[] mean = new float[3];
                synchronized (samples) {
                    for (float[] sample : samples) for (int i = 0; i < 3; i++) mean[i] += sample[i] / samples.size();
                    for (float[] sample : samples) if (distance(sample, mean) > 0.30)
                        throw new IllegalStateException("Original accelerometer is moving; cannot establish stable baseline");
                }
                double norm = norm(mean);
                if (!Double.isFinite(norm) || norm < 4 || norm > 15)
                    throw new IllegalStateException("Original accelerometer baseline has an unsupported magnitude");
                return mean;
            } finally {
                manager.unregisterListener(listener);
                thread.quitSafely();
                thread.join(400);
            }
        }
    }

    private static double norm(float[] values) {
        double sum = 0; for (int i = 0; i < 3; i++) sum += (double) values[i] * values[i];
        return Math.sqrt(sum);
    }

    private static double distance(float[] left, float[] right) {
        double sum = 0; for (int i = 0; i < 3; i++) { double difference = left[i] - right[i]; sum += difference * difference; }
        return Math.sqrt(sum);
    }

    private static float[] baseline(Properties owner) {
        return new float[] {Float.parseFloat(owner.getProperty("x")), Float.parseFloat(owner.getProperty("y")),
                Float.parseFloat(owner.getProperty("z"))};
    }

    private static void renew() throws Exception { write(new File(session, "lease"), Long.toString(now())); }
    private static long age(File file) throws Exception { return now() - Long.parseLong(read(file).trim()); }

    private static void controlReader() {
        Thread reader = new Thread(() -> {
            try (BufferedReader input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.US_ASCII))) {
                String line;
                while ((line = input.readLine()) != null) {
                    if (line.length() > 128) throw new IllegalArgumentException("Control line exceeds limit");
                    String[] fields = line.trim().split("\\s+");
                    if (fields.length == 1 && fields[0].equals("PING")) renew();
                    else if (fields.length == 1 && fields[0].equals("STOP")) { stopping = true; return; }
                    else if (fields.length == 2 && (fields[0].equals("PAUSE") || fields[0].equals("RESUME"))) {
                        Integer.parseInt(fields[1]); commands.add(fields);
                    } else if (fields.length == 3 && fields[0].equals("CADENCE")) {
                        Integer.parseInt(fields[1]); int value = Integer.parseInt(fields[2]);
                        if (value < 45 || value > 200) throw new IllegalArgumentException("Cadence outside 45..200");
                        commands.add(fields);
                    } else throw new IllegalArgumentException("Unknown control command");
                }
            } catch (Throwable failure) { emit("error", "message", describe(failure)); }
            finally { stopping = true; }
        }, "host-control-lease");
        reader.setDaemon(true); reader.start();
    }

    private static String restore(API api, Properties owner, boolean untouched) throws Exception {
        if (!ours(properties(new File(ROOT, "owner.properties")))) throw new IllegalStateException("Session ownership changed; refusing restoration");
        List<String> cleanupErrors = new ArrayList<>();
        if (api != null && api.initialized) {
            if (api.usable) try { api.inject(baseline(owner)); } catch (Throwable error) { cleanupErrors.add(describe(error)); }
            try { api.close(); } catch (Throwable error) { cleanupErrors.add(describe(error)); }
        }
        String current = mode();
        if (current.equals("DATA_INJECTION") && !untouched) {
            command("/system/bin/dumpsys", "sensorservice", "enable");
        } else if (!current.equals("NORMAL")) {
            throw new IllegalStateException("Unknown or foreign SensorService mode; refusing to change it: " + current);
        }
        if (!mode().equals("NORMAL")) throw new IllegalStateException("SensorService did not restore NORMAL");
        if (api == null) api = new API();
        float[] actual = api.capture();
        double error = distance(actual, baseline(owner));
        if (error > BASELINE_TOLERANCE) throw new IllegalStateException("Restored accelerometer differs from original baseline: " + error);
        // A broken injection queue can still recover correctly when NORMAL resumes.
        return json("stopped", "restored", true, "mode", "NORMAL", "baseline_verified", true,
                "baseline_error", error, "cycles", Long.parseLong(owner.getProperty("cycles", "0")),
                "cleanup_notes", String.join("; ", cleanupErrors));
    }

    private static void finishJournal(Properties owner, String result, boolean success) throws Exception {
        write(new File(session, "result.json"), result);
        if (success) {
            File journal = new File(ROOT, "owner.properties");
            if (!ours(properties(journal)) || !journal.delete()) throw new IllegalStateException("Cannot release owned session journal");
        } else {
            owner.setProperty("phase", "FAILED"); saveOwner(owner);
        }
    }

    private static void watch() throws Exception {
        // ADB disconnects/process-group termination must not kill the recovery process.
        Os.setsid();
        API api = new API();
        File journal = new File(ROOT, "owner.properties");
        Properties owner = properties(journal);
        if (!ours(owner)) throw new IllegalStateException("Watchdog token does not own the journal");
        write(new File(session, "watchdog.ready"), token);
        long stopSeen = 0;
        while (journal.exists()) {
            owner = properties(journal);
            if (!ours(owner)) return;
            write(new File(session, "watchdog.live"), Long.toString(now()));
            boolean processAlive = sameProcess(owner);
            boolean expired;
            long progressLimit = owner.getProperty("phase").equals("RUNNING") ? PROGRESS_NS : 10_000_000_000L;
            try { expired = age(new File(session, "lease")) > LEASE_NS || age(new File(session, "progress")) > progressLimit; }
            catch (Exception missing) { expired = true; }
            boolean stopFile = new File(session, "stop").exists();
            if (expired || stopFile) {
                if (stopSeen == 0) stopSeen = now();
            } else stopSeen = 0;
            if (!processAlive || (stopSeen != 0 && now() - stopSeen > 2_000_000_000L)) {
                if (processAlive && sameProcess(owner)) android.os.Process.killProcess(Integer.parseInt(owner.getProperty("pid")));
                try (RandomAccessFile lockFile = new RandomAccessFile(new File(ROOT, "owner.lock"), "rw");
                     FileChannel channel = lockFile.getChannel()) {
                    FileLock lock = null;
                    long deadline = now() + 1_000_000_000L;
                    while (lock == null && now() < deadline) { lock = channel.tryLock(); if (lock == null) Thread.sleep(20); }
                    if (lock == null) throw new IllegalStateException("Cannot acquire terminated session lock");
                    try {
                        if (!journal.exists() || !ours(properties(journal))) return;
                        String result;
                        boolean success = false;
                        try { result = restore(api, owner, owner.getProperty("phase").equals("PREPARING")); success = true; }
                        catch (Throwable failure) { result = json("stopped", "restored", false, "mode", "UNKNOWN", "message", describe(failure)); }
                        finishJournal(owner, result, success);
                    } finally { lock.release(); }
                }
                return;
            }
            Thread.sleep(100);
        }
    }

    private static void run(int requested, boolean initialPaused, int maximumCycles) throws Exception {
        cadence = requested; paused = initialPaused;
        File journal = new File(ROOT, "owner.properties");
        API api = null;
        Properties owner = null;
        boolean mutated = false;
        boolean restored = false;
        String result = null;
        FileLock lock = null;
        try (RandomAccessFile lockFile = new RandomAccessFile(new File(ROOT, "owner.lock"), "rw");
             FileChannel channel = lockFile.getChannel()) {
            lock = channel.tryLock();
            if (lock == null) throw new IllegalStateException("Another owned sensor session is active");
            if (journal.exists()) throw new IllegalStateException("Unfinished sensor session exists; refusing takeover");
            if (!mode().equals("NORMAL")) throw new IllegalStateException("Existing SensorService mode is not NORMAL");
            api = new API();
            float[] baseline = api.capture();
            owner = new Properties();
            owner.setProperty("token", token); owner.setProperty("pid", Integer.toString(android.os.Process.myPid()));
            owner.setProperty("start", processStart(android.os.Process.myPid()));
            owner.setProperty("phase", "PREPARING"); owner.setProperty("cycles", "0");
            owner.setProperty("x", Float.toString(baseline[0])); owner.setProperty("y", Float.toString(baseline[1]));
            owner.setProperty("z", Float.toString(baseline[2])); saveOwner(owner);
            renew(); write(new File(session, "progress"), Long.toString(now()));
            controlReader();
            java.lang.Process watchdog = new ProcessBuilder("/system/bin/app_process", "-Djava.class.path=" + System.getProperty("java.class.path"),
                    "/system/bin", CLASS, "watch", ROOT, token)
                    .redirectInput(new File("/dev/null")).redirectErrorStream(true)
                    .redirectOutput(new File(session, "watchdog.log")).start();
            long watchdogDeadline = now() + 4_000_000_000L;
            while (!new File(session, "watchdog.ready").exists()) {
                if (!watchdog.isAlive() || now() > watchdogDeadline) throw new IllegalStateException("Independent watchdog did not become ready");
                if (stopping) throw new IllegalStateException("Stopped before enabling data injection");
                Thread.sleep(20);
            }
            if (!read(new File(session, "watchdog.ready")).equals(token)) throw new IllegalStateException("Watchdog token mismatch");
            // Recheck inside the lock immediately before entering the global mode.
            if (!mode().equals("NORMAL")) throw new IllegalStateException("Sensor mode changed during startup");
            owner.setProperty("phase", "ENTERING"); saveOwner(owner);
            mutated = true;
            command("/system/bin/dumpsys", "sensorservice", "data_injection", "com.android.shell");
            if (!mode().equals("DATA_INJECTION")) throw new IllegalStateException("HAL did not actually enter DATA_INJECTION");
            api.initialize();
            owner.setProperty("phase", "RUNNING"); saveOwner(owner);
            write(new File(session, "progress"), Long.toString(now()));
            emit("ready", "mode", "DATA_INJECTION", "watchdog", true, "cadence", cadence, "paused", paused, "sample_hz", 50);
            long previous = now(); long lastStatus = 0; long lastProgress = 0; long cycles = 0;
            double phase = 0; boolean previousPaused = paused;
            while (!stopping) {
                long actual = now();
                if (age(new File(session, "lease")) > LEASE_NS) throw new IllegalStateException("Host lease expired");
                if (age(new File(session, "watchdog.live")) > 1_500_000_000L) throw new IllegalStateException("Independent watchdog stopped reporting");
                if (new File(session, "stop").exists()) break;
                if (actual - previous > 100_000_000L) throw new IllegalStateException("50Hz scheduler stalled; refusing catch-up bursts");
                List<String[]> acknowledgements = new ArrayList<>(); String[] control;
                while ((control = commands.poll()) != null) {
                    if (control[0].equals("PAUSE")) paused = true;
                    else if (control[0].equals("RESUME")) paused = false;
                    else cadence = Integer.parseInt(control[2]);
                    acknowledgements.add(control);
                }
                if (paused || previousPaused != paused) phase = 0;
                else phase += (actual - previous) * cadence / 60_000_000_000.0;
                previousPaused = paused; previous = actual;
                if (phase >= 1) { cycles += (long) phase; phase %= 1; }
                if (maximumCycles > 0 && cycles >= maximumCycles) {
                    owner.setProperty("cycles", Long.toString(cycles)); api.inject(baseline); break;
                }
                float[] values = baseline.clone();
                if (!paused) {
                    double scale = 1 + (12.0 / norm(baseline)) * (1 - Math.cos(2 * Math.PI * phase)) / 2;
                    for (int axis = 0; axis < 3; axis++) values[axis] *= scale;
                }
                api.inject(values);
                for (String[] acknowledgement : acknowledgements) emit("ack", "id", Integer.parseInt(acknowledgement[1]),
                        "command", acknowledgement[0], "ok", true, "paused", paused, "cadence", cadence);
                if (actual - lastProgress > 150_000_000L) { write(new File(session, "progress"), Long.toString(actual)); lastProgress = actual; }
                if (actual - lastStatus > 500_000_000L) { emit("status", "cycles", cycles, "paused", paused, "cadence", cadence); lastStatus = actual; }
                owner.setProperty("cycles", Long.toString(cycles));
                long remaining = actual + SAMPLE_NS - now();
                if (remaining > 0) Thread.sleep(remaining / 1_000_000L, (int) (remaining % 1_000_000L));
            }
        } catch (Throwable failure) {
            emit("error", "message", describe(failure));
        } finally {
            if (lock != null && lock.isValid()) {
                // Closing the try-with-resources channel releases the lock before finally.
                lock.release();
            }
            // Reacquire below; a surviving watchdog may already be restoring the same token.
            if (owner != null) {
                try (RandomAccessFile file = new RandomAccessFile(new File(ROOT, "owner.lock"), "rw"); FileChannel channel = file.getChannel()) {
                    FileLock cleanupLock = channel.tryLock();
                    if (cleanupLock != null) {
                        try {
                            if (journal.exists() && ours(properties(journal))) {
                                try { result = restore(api, owner, !mutated); restored = true; }
                                catch (Throwable failure) { result = json("stopped", "restored", false, "mode", "UNKNOWN", "message", describe(failure)); }
                                finishJournal(owner, result, restored);
                            }
                        } finally { cleanupLock.release(); }
                    }
                } catch (Throwable failure) { result = json("stopped", "restored", false, "mode", "UNKNOWN", "message", describe(failure)); }
            } else {
                // No journal means this process never requested a HAL mode change.
                String current;
                try { current = mode(); } catch (Throwable failure) { current = "UNKNOWN"; }
                result = json("stopped", "restored", current.equals("NORMAL"), "mode", current, "untouched", true);
            }
            if (result != null) { System.out.println(result); System.out.flush(); }
        }
    }

    public static void main(String[] args) {
        int exitCode = 1;
        try {
            if (args.length < 3 || !ROOT.equals(args[1]) || !args[2].matches("[0-9a-f]{32}"))
                throw new IllegalArgumentException("Invalid helper identity or root");
            token = args[2]; session = new File(ROOT, "session-" + token);
            if (!session.isDirectory()) throw new IllegalStateException("Session directory missing");
            if (args[0].equals("watch") && args.length == 3) { watch(); exitCode = 0; }
            else if (args[0].equals("run") && args.length == 6) {
                int requested = Integer.parseInt(args[3]); int cycles = Integer.parseInt(args[5]);
                if (requested < 45 || requested > 200 || cycles < 0 || cycles > 1000
                        || !(args[4].equals("true") || args[4].equals("false"))) throw new IllegalArgumentException("Invalid cadence/cycle settings");
                run(requested, Boolean.parseBoolean(args[4]), cycles); exitCode = 0;
            } else throw new IllegalArgumentException("Unknown helper mode");
        } catch (Throwable failure) {
            System.err.println(describe(failure));
        }
        System.exit(exitCode);
    }
}
