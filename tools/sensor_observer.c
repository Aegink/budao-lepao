/*
 * Independent Android accelerometer observer. It subscribes to sensor events;
 * it does not inject values, shake the emulator, or interact with any app.
 *
 * Usage: sensor_observer [duration_seconds] [--receipt-times]
 * Duration defaults to 45 seconds; maximum 3600.
 * stdout: READY,<CLOCK_MONOTONIC nanoseconds>, then timestamp_ns,x,y,z rows.
 * With --receipt-times, each row adds CLOCK_MONOTONIC receipt_ns as column 5.
 * Sensor event timestamps use Android elapsed realtime (CLOCK_BOOTTIME).
 * stderr includes both start clocks so their offset can be accounted for.
 *
 * Android NDK build (x86_64, API 26):
 * x86_64-linux-android26-clang -std=c11 -O2 -Wall -Wextra -Werror \
 *   -fPIE -pie sensor_observer.c -o sensor_observer -landroid -lm
 */
#define _POSIX_C_SOURCE 200809L

#include <android/looper.h>
#include <android/sensor.h>
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static volatile sig_atomic_t stop_signal = 0;

static void request_stop(int signum) {
    stop_signal = signum;
}

static int64_t clock_ns(clockid_t clock_id) {
    struct timespec value;
    if (clock_gettime(clock_id, &value) != 0) {
        return -1;
    }
    return (int64_t)value.tv_sec * INT64_C(1000000000) + value.tv_nsec;
}

int main(int argc, char **argv) {
    double seconds = 45.0;
    int receipt_times = 0;
    int duration_seen = 0;
    if (argc > 3) {
        fprintf(stderr, "Usage: %s [duration_seconds: 0.1..3600] [--receipt-times]\n", argv[0]);
        return 2;
    }
    for (int argument = 1; argument < argc; ++argument) {
        if (strcmp(argv[argument], "--receipt-times") == 0 && !receipt_times) {
            receipt_times = 1;
            continue;
        }
        if (duration_seen) {
            fprintf(stderr, "Usage: %s [duration_seconds: 0.1..3600] [--receipt-times]\n", argv[0]);
            return 2;
        }
        char *end = NULL;
        errno = 0;
        seconds = strtod(argv[argument], &end);
        if (errno != 0 || end == argv[argument] || *end != '\0' || !isfinite(seconds)
                || seconds < 0.1 || seconds > 3600.0) {
            fprintf(stderr, "Invalid duration: expected 0.1..3600 seconds\n");
            return 2;
        }
        duration_seen = 1;
    }

    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = request_stop;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, NULL) != 0
            || sigaction(SIGTERM, &action, NULL) != 0) {
        fprintf(stderr, "Cannot install signal handlers: %s\n", strerror(errno));
        return 1;
    }
    /* An abandoned stdout pipe should still release this observer's queue. */
    action.sa_handler = SIG_IGN;
    if (sigaction(SIGPIPE, &action, NULL) != 0) {
        fprintf(stderr, "Cannot ignore SIGPIPE: %s\n", strerror(errno));
        return 1;
    }
    setvbuf(stdout, NULL, _IOLBF, 0);

    ASensorManager *manager = ASensorManager_getInstanceForPackage("com.android.shell");
    if (manager == NULL) {
        fprintf(stderr, "No sensor manager for com.android.shell\n");
        return 1;
    }
    const ASensor *sensor = ASensorManager_getDefaultSensor(manager, ASENSOR_TYPE_ACCELEROMETER);
    if (sensor == NULL) {
        fprintf(stderr, "No TYPE_ACCELEROMETER sensor\n");
        return 1;
    }
    ALooper *looper = ALooper_prepare(ALOOPER_PREPARE_ALLOW_NON_CALLBACKS);
    if (looper == NULL) {
        fprintf(stderr, "Cannot prepare sensor looper\n");
        return 1;
    }
    ASensorEventQueue *queue = ASensorManager_createEventQueue(manager, looper, 1, NULL, NULL);
    if (queue == NULL) {
        fprintf(stderr, "Cannot create sensor event queue\n");
        return 1;
    }

    const int32_t period_us = 10000;
    const int min_delay_us = ASensor_getMinDelay(sensor);
    fprintf(stderr, "sensor=%s vendor=%s type=%d min_delay_us=%d requested_period_us=%d\n",
            ASensor_getName(sensor), ASensor_getVendor(sensor), ASensor_getType(sensor),
            min_delay_us, period_us);
    int registered = 0;
    int result = 1;
    uint64_t count = 0;
    int64_t started_ns = -1;
    int enable_status = ASensorEventQueue_registerSensor(queue, sensor, period_us, 0);
    if (enable_status < 0) {
        fprintf(stderr, "Accelerometer registration failed: status=%d\n", enable_status);
        goto cleanup;
    }
    registered = 1;
    started_ns = clock_ns(CLOCK_MONOTONIC);
    const int64_t started_boot_ns = clock_ns(CLOCK_BOOTTIME);
    if (started_ns < 0 || started_boot_ns < 0) {
        fprintf(stderr, "Cannot read start clocks: %s\n", strerror(errno));
        goto cleanup;
    }
    const int64_t deadline_ns = started_ns + (int64_t)(seconds * 1000000000.0);
    fprintf(stderr, "start_monotonic_ns=%" PRId64 " start_boottime_ns=%" PRId64
            " boottime_minus_monotonic_ns=%" PRId64 " duration_s=%.3f receipt_times=%d\n",
            started_ns, started_boot_ns, started_boot_ns - started_ns, seconds, receipt_times);
    if (printf("READY,%" PRId64 "\n", started_ns) < 0 || fflush(stdout) != 0) {
        fprintf(stderr, "Cannot write READY: %s\n", strerror(errno));
        goto cleanup;
    }

    result = 0;
    while (!stop_signal) {
        int64_t now_ns = clock_ns(CLOCK_MONOTONIC);
        if (now_ns < 0) {
            fprintf(stderr, "Cannot read duration clock: %s\n", strerror(errno));
            result = 1;
            break;
        }
        if (now_ns >= deadline_ns) {
            break;
        }
        int timeout_ms = (int)((deadline_ns - now_ns + 999999) / 1000000);
        if (timeout_ms > 100) {
            timeout_ms = 100;
        }
        errno = 0;
        const int poll_status = ALooper_pollOnce(timeout_ms, NULL, NULL, NULL);
        if (poll_status == ALOOPER_POLL_ERROR) {
            if (stop_signal || errno == EINTR) {
                continue;
            }
            fprintf(stderr, "Sensor looper failed: errno=%d\n", errno);
            result = 1;
            break;
        }
        ASensorEvent events[64];
        ssize_t received;
        do {
            /* In receipt mode, timestamp each individual dequeue before any output. */
            received = ASensorEventQueue_getEvents(queue, events, receipt_times ? 1 : 64);
            const int64_t receipt_ns = receipt_times && received > 0 ? clock_ns(CLOCK_MONOTONIC) : 0;
            if (receipt_ns < 0) {
                fprintf(stderr, "Cannot read sensor receipt clock: %s\n", strerror(errno));
                result = 1;
                goto cleanup;
            }
            if (received < 0 && received != -EAGAIN && received != -EWOULDBLOCK
                    && received != -EINTR) {
                fprintf(stderr, "Reading sensor events failed: status=%zd\n", received);
                result = 1;
                goto cleanup;
            }
            for (ssize_t index = 0; index < received; ++index) {
                const ASensorEvent *event = &events[index];
                if (event->type != ASENSOR_TYPE_ACCELEROMETER) {
                    continue;
                }
                const int written = receipt_times
                    ? printf("%" PRId64 ",%.9g,%.9g,%.9g,%" PRId64 "\n", event->timestamp,
                        (double)event->acceleration.x, (double)event->acceleration.y,
                        (double)event->acceleration.z, receipt_ns)
                    : printf("%" PRId64 ",%.9g,%.9g,%.9g\n", event->timestamp,
                        (double)event->acceleration.x, (double)event->acceleration.y,
                        (double)event->acceleration.z);
                if (written < 0) {
                    fprintf(stderr, "Cannot write sensor row: %s\n", strerror(errno));
                    result = 1;
                    goto cleanup;
                }
                ++count;
            }
            now_ns = clock_ns(CLOCK_MONOTONIC);
            if (now_ns < 0) {
                fprintf(stderr, "Cannot read duration clock: %s\n", strerror(errno));
                result = 1;
                goto cleanup;
            }
        } while (received > 0 && !stop_signal && now_ns < deadline_ns);
    }
    if (count == 0 && !stop_signal) {
        fprintf(stderr, "No accelerometer events received\n");
        result = 3;
    }

cleanup:
    if (registered) {
        const int disable_status = ASensorEventQueue_disableSensor(queue, sensor);
        if (disable_status < 0) {
            fprintf(stderr, "Disabling observer subscription failed: status=%d\n", disable_status);
            result = 1;
        }
    }
    const int destroy_status = ASensorManager_destroyEventQueue(manager, queue);
    if (destroy_status < 0) {
        fprintf(stderr, "Destroying observer queue failed: status=%d\n", destroy_status);
        result = 1;
    }
    fprintf(stderr, "events=%" PRIu64 " stop_signal=%d result=%d\n", count, stop_signal, result);
    if (fflush(stdout) != 0) {
        fprintf(stderr, "Cannot flush sensor output: %s\n", strerror(errno));
        result = 1;
    }
    return stop_signal && result == 0 ? 128 + stop_signal : result;
}
