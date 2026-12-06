/*
 * MISRC GUI - dongle audio level probe. See gui_audio_level.h.
 *
 * No ALSA calls here and none may be added: the capture is an ffmpeg child.
 */
#include "gui_audio_level.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ------------------------------------------------------------ pure parts */

bool gui_audio_level_parse_line(const char *line, float *peak_db)
{
    if (!line || !peak_db) return false;
    const char *key = strstr(line, "Peak_level=");
    if (!key) return false;
    const char *v = key + strlen("Peak_level=");
    float db;
    if (strncmp(v, "-inf", 4) == 0 || strncmp(v, "inf", 3) == 0) {
        db = -90.0f;
    } else {
        char *end = NULL;
        double d = strtod(v, &end);
        if (end == v || !isfinite(d)) return false;
        db = (float)d;
    }
    if (db < -90.0f) db = -90.0f;
    if (db > 0.0f) db = 0.0f;
    *peak_db = db;
    return true;
}

float gui_audio_level_fill(float peak_db)
{
    float f = (peak_db + 60.0f) / 60.0f;
    if (f < 0.0f) f = 0.0f;
    if (f > 1.0f) f = 1.0f;
    return f;
}

bool gui_audio_level_device_ok(const char *device)
{
    if (!device || !device[0]) return false;
    static const char *const kinds[] = { "dsnoop", "hw", "plughw", "default", "sysdefault" };
    for (size_t i = 0; i < sizeof(kinds) / sizeof(kinds[0]); i++) {
        size_t n = strlen(kinds[i]);
        if (strncmp(device, kinds[i], n) != 0) continue;
        const char *rest = device + n;
        if (*rest == '\0') return true;
        if (*rest != ':') return false;
        for (rest++; *rest; rest++) {
            char c = *rest;
            bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                      c == '_' || c == '=' || c == ',' || c == '.' || c == '-';
            if (!ok) return false;
        }
        return strlen(device) < 160;
    }
    return false;
}

int gui_audio_level_selftest_main(void)
{
    int fails = 0;
    float v = 0;
    struct { const char *dev; bool ok; } devs[] = {
        { "dsnoop:CARD=Device,DEV=0,FORMAT=S16_LE,RATE=48000", true },
        { "hw:2,0", true },
        { "hw:CARD=Device,DEV=0", true },
        { "plughw:CARD=wm_ref_audio", true },
        { "default", true },
        { "lavfi:amovie=/etc/passwd", false },
        { "lavfi:sine", false },
        { "/etc/passwd", false },
        { "http://example.invalid/x", false },
        { "dsnoop:CARD=a b", false },
        { "dsnoop:CARD=a;b", false },
        { "-f", false },
        { "", false },
    };
    for (size_t i = 0; i < sizeof(devs) / sizeof(devs[0]); i++) {
        bool pass = gui_audio_level_device_ok(devs[i].dev) == devs[i].ok;
        printf("%s: device name \"%s\"\n", pass ? "PASS" : "FAIL", devs[i].dev);
        fails += !pass;
    }
    struct { const char *line; bool ok; float db; } cases[] = {
        { "lavfi.astats.Overall.Peak_level=-12.345", true, -12.345f },
        { "[Parsed_ametadata_1 @ 0x7f6e] lavfi.astats.Overall.Peak_level=-30.105120", true, -30.10512f },
        { "lavfi.astats.Overall.Peak_level=-inf",    true, -90.0f },
        { "lavfi.astats.Overall.Peak_level=0.000000", true, 0.0f },
        { "lavfi.astats.Overall.Peak_level=3.5",     true, 0.0f },     /* clamped */
        { "lavfi.astats.Overall.Peak_level=nonsense", false, 0 },
        { "frame:0    pts:0       pts_time:0",        false, 0 },
        { "",                                          false, 0 },
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        bool ok = gui_audio_level_parse_line(cases[i].line, &v);
        bool pass = (ok == cases[i].ok) && (!ok || fabsf(v - cases[i].db) < 0.001f);
        printf("%s: parse \"%s\"\n", pass ? "PASS" : "FAIL", cases[i].line);
        fails += !pass;
    }
    bool fill_ok = gui_audio_level_fill(-90) == 0.0f && gui_audio_level_fill(0) == 1.0f &&
                   fabsf(gui_audio_level_fill(-30) - 0.5f) < 0.001f;
    printf("%s: meter fill\n", fill_ok ? "PASS" : "FAIL");
    fails += !fill_ok;
    printf(fails ? "audio level selftest: FAIL (%d)\n" : "audio level selftest: PASS\n", fails);
    return fails ? 1 : 0;
}

/* ------------------------------------------------------------ the probe */

#if defined(__linux__) && !defined(__ANDROID__)

#include "../output/gui_video_record.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

#define LEVEL_RETRY_SECONDS  3.0
#define LEVEL_STALE_SECONDS  1.0

static struct {
    char   device[160];      /* what was asked for */
    bool   test_source;      /* device is a lavfi graph: only --audio-level-test may set this */
    pid_t  pid;              /* 0 when no child */
    int    fd;               /* read end of the child's stderr, -1 if none */
    char   buf[512];
    size_t len;
    double spawned_at;
    double last_reading_at;
    double failed_at;
    audio_level_status_t st;
} L = { .fd = -1 };

static double now_s(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void kill_child(void)
{
    if (L.pid > 0) {
        kill(L.pid, SIGTERM);
        /* Bounded reap: ffmpeg exits at once on SIGTERM; SIGKILL if not. */
        for (int i = 0; i < 20; i++) {
            if (waitpid(L.pid, NULL, WNOHANG) != 0) { L.pid = 0; break; }
            struct timespec ts = { 0, 10 * 1000 * 1000 };
            nanosleep(&ts, NULL);
        }
        if (L.pid > 0) { kill(L.pid, SIGKILL); waitpid(L.pid, NULL, 0); L.pid = 0; }
    }
    if (L.fd >= 0) { close(L.fd); L.fd = -1; }
    L.len = 0;
}

static void fail(const char *why)
{
    kill_child();
    L.st.state = AUDIO_LEVEL_FAILED;
    snprintf(L.st.note, sizeof(L.st.note), "%s", why);
    L.failed_at = now_s();
}

static void spawn_probe(void)
{
    const char *ff = gui_video_record_ffmpeg_path();
    if (!ff || !ff[0]) { fail("ffmpeg not found"); return; }

    int pfd[2];
    if (pipe2(pfd, O_CLOEXEC) < 0) { fail("pipe failed"); return; }

    bool lavfi = L.test_source;
    char *argv[24];
    int n = 0;
    argv[n++] = (char *)ff;
    argv[n++] = "-hide_banner";
    argv[n++] = "-nostats";
    /* info, not error: ametadata's direct mode reports through the log, and
     * the file= output sits in a stdio buffer for seconds on a pipe. The
     * readings therefore arrive on STDERR, which is what we read. */
    argv[n++] = "-loglevel";
    argv[n++] = "info";
    if (lavfi) {
        argv[n++] = "-re";
        argv[n++] = "-f"; argv[n++] = "lavfi";
        argv[n++] = "-i"; argv[n++] = L.device;
    } else {
        /* The pinned dsnoop name already fixes format and rate; -ac matches
         * what the recorder asks for. */
        argv[n++] = "-f"; argv[n++] = "alsa";
        argv[n++] = "-ac"; argv[n++] = "2";
        argv[n++] = "-i"; argv[n++] = L.device;
    }
    argv[n++] = "-af";
    argv[n++] = "astats=metadata=1:reset=1:length=0.1,"
                "ametadata=print:key=lavfi.astats.Overall.Peak_level:direct=1";
    argv[n++] = "-f"; argv[n++] = "null";
    argv[n++] = "-";
    argv[n] = NULL;

    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_adddup2(&fa, pfd[1], 2);
    posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_addopen(&fa, 1, "/dev/null", O_WRONLY, 0);
    pid_t pid = 0;
    int rc = posix_spawn(&pid, ff, &fa, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    close(pfd[1]);
    if (rc != 0) {
        close(pfd[0]);
        fail("could not start ffmpeg");
        return;
    }
    fcntl(pfd[0], F_SETFL, fcntl(pfd[0], F_GETFL) | O_NONBLOCK);
    L.pid = pid;
    L.fd = pfd[0];
    L.len = 0;
    L.spawned_at = now_s();
    L.last_reading_at = 0.0;
    L.st.state = AUDIO_LEVEL_STARTING;
    L.st.note[0] = '\0';
}

/* `test_source` is true only from gui_audio_level_test_main: a "lavfi:" device
 * is an ffmpeg filter graph, which can read local files, so it must never be
 * reachable from a setting. */
static void level_want(const char *device, bool test_source)
{
    if (!device || !device[0]) {
        if (L.pid > 0 || L.fd >= 0) kill_child();
        L.device[0] = '\0';
        L.test_source = false;
        L.st.state = AUDIO_LEVEL_IDLE;
        L.st.note[0] = '\0';
        return;
    }
    if (strcmp(L.device, device) != 0 || L.test_source != test_source) {   /* a different device */
        kill_child();
        snprintf(L.device, sizeof(L.device), "%s", device);
        L.test_source = test_source;
        L.st.state = AUDIO_LEVEL_IDLE;
        L.failed_at = 0.0;
    }
    if (L.pid > 0) return;
    if (!test_source && !gui_audio_level_device_ok(L.device)) {
        L.st.state = AUDIO_LEVEL_FAILED;
        snprintf(L.st.note, sizeof(L.st.note), "not an ALSA device name");
        L.failed_at = now_s();
        return;
    }
    if (L.st.state == AUDIO_LEVEL_FAILED && now_s() - L.failed_at < LEVEL_RETRY_SECONDS) return;
    spawn_probe();
}

void gui_audio_level_want(const char *device) { level_want(device, false); }

void gui_audio_level_poll(void)
{
    if (L.fd < 0) return;
    char tmp[256];
    for (;;) {
        ssize_t r = read(L.fd, tmp, sizeof(tmp));
        if (r > 0) {
            for (ssize_t i = 0; i < r; i++) {
                char c = tmp[i];
                if (c == '\n' || L.len >= sizeof(L.buf) - 1) {
                    L.buf[L.len] = '\0';
                    float db;
                    if (gui_audio_level_parse_line(L.buf, &db)) {
                        L.st.peak_db = db;
                        L.last_reading_at = now_s();
                    }
                    L.len = 0;
                    if (c != '\n') L.buf[L.len++] = c;
                } else {
                    L.buf[L.len++] = c;
                }
            }
            continue;
        }
        if (r == 0) { /* EOF: the child is gone */
            int status = 0;
            if (L.pid > 0) waitpid(L.pid, &status, 0);
            L.pid = 0;
            fail(now_s() - L.spawned_at < 5.0 ? "could not open the dongle's audio (busy or missing)"
                                              : "the audio probe stopped");
            return;
        }
        if (errno != EAGAIN && errno != EINTR) { fail("probe read failed"); return; }
        break;
    }
    double t = now_s();
    if (L.last_reading_at > 0.0 && t - L.last_reading_at <= LEVEL_STALE_SECONDS) {
        L.st.state = AUDIO_LEVEL_LIVE;
    } else if (L.st.state == AUDIO_LEVEL_LIVE || L.st.state == AUDIO_LEVEL_STALE) {
        L.st.state = AUDIO_LEVEL_STALE;
    }
}

audio_level_status_t gui_audio_level_status(void) { return L.st; }

int gui_audio_level_test_main(const char *device, int seconds)
{
    if (!device || !device[0]) {
        fprintf(stderr, "usage: --audio-level-test <alsa-device|lavfi:graph> [secs]\n"
                        "  e.g. --audio-level-test lavfi:sine=frequency=440:sample_rate=48000 3\n");
        return 2;
    }
    if (seconds <= 0) seconds = 3;
    /* The one place a "lavfi:<graph>" test source is allowed. */
    const bool lavfi_dev = strncmp(device, "lavfi:", 6) == 0;
    const char *want_dev = lavfi_dev ? device + 6 : device;
    level_want(want_dev, lavfi_dev);
    int readings = 0;
    float last = -999.0f;
    double end = now_s() + seconds;
    while (now_s() < end) {
        level_want(want_dev, lavfi_dev);
        gui_audio_level_poll();
        audio_level_status_t s = gui_audio_level_status();
        if (s.state == AUDIO_LEVEL_FAILED) {
            fprintf(stderr, "[AUTO] level probe failed: %s\n", s.note);
            break;
        }
        if (s.state == AUDIO_LEVEL_LIVE && s.peak_db != last) {
            last = s.peak_db;
            readings++;
            printf("[AUTO] level: %.1f dBFS\n", (double)s.peak_db);
        }
        struct timespec ts = { 0, 20 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
    level_want("", false);
    printf("audio level test: %d reading(s)\n", readings);
    return readings > 0 ? 0 : 1;
}

#else  /* not Linux: no ALSA, no dongle */

void gui_audio_level_want(const char *device) { (void)device; }
void gui_audio_level_poll(void) { }
audio_level_status_t gui_audio_level_status(void)
{
    audio_level_status_t s;
    memset(&s, 0, sizeof(s));
    return s;
}
int gui_audio_level_test_main(const char *device, int seconds)
{
    (void)device; (void)seconds;
    fprintf(stderr, "audio level probe requires Linux\n");
    return 2;
}

#endif
