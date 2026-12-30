/*
 * Caption-recorder stop harness (Linux only; compiled and run by
 * ci_guard_tests.py together with gui_cc_record.c, standalone -- see
 * gui_cc_record_argv_harness.c for why that module has no project includes).
 *
 * On stop, gui_cc_record_finish() waits for the caption ffmpeg on the finalize
 * thread while the frame loop keeps calling gui_cc_record_poll(). When poll()
 * could reap the child too, it cleared the pid under finish(), which then ran
 * kill(0, SIGTERM): a signal to every process in the group. From a GNOME
 * launcher that group is the whole desktop session (2026-12-29).
 *
 * poll() runs far faster here than a frame loop does, so the old code loses the
 * race on nearly every round. The test runs in a session of its own: a
 * regression can signal only this harness, never the guard suite's caller.
 */
#include "gui_cc_record.h"

#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define ROUNDS 3
#define STOP_LIMIT_S 4.0   /* the stub needs ~0.3 s; the module escalates at 8 s */

static volatile sig_atomic_t s_got_term;
static atomic_bool s_finished;

static void on_term(int sig) { (void)sig; s_got_term = 1; }

static double now_s(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void nap_us(long us)
{
    struct timespec ts = { 0, us * 1000 };
    nanosleep(&ts, NULL);
}

static void *finish_thread(void *arg)
{
    (void)arg;
    gui_cc_record_finish();
    atomic_store(&s_finished, true);
    return NULL;
}

/* Start the stub and wait until it can take a SIGINT. */
static int start_child(const char *out, const char *ready)
{
    char err[256];
    unlink(ready);
    if (gui_cc_record_start("/dev/null", out, err, sizeof(err)) != 0) {
        printf("FAIL: gui_cc_record_start: %s\n", err);
        return -1;
    }
    double deadline = now_s() + 10.0;
    while (access(ready, F_OK) != 0) {
        if (now_s() > deadline) { printf("FAIL: the stand-in ffmpeg never started\n"); return -1; }
        nap_us(2000);
    }
    return 0;
}

static int check_stop(const char *what, double took)
{
    gui_cc_record_status_t s = gui_cc_record_get_status();
    if (s_got_term) {
        printf("FAIL: %s signalled the whole process group with SIGTERM\n", what);
        return 1;
    }
    if (took > STOP_LIMIT_S) {
        printf("FAIL: %s took %.1f s to see that the child had gone\n", what, took);
        return 1;
    }
    if (gui_cc_record_is_running() || s.child_pid != 0) {
        printf("FAIL: %s left the child marked as running\n", what);
        return 1;
    }
    if (s.error) {
        printf("FAIL: %s reported a requested stop as an error: %s\n", what, s.err_text);
        return 1;
    }
    return 0;
}

static int run(const char *out, const char *ready)
{
    /* finish() on its own thread against a frame loop that keeps polling. */
    for (int i = 0; i < ROUNDS; i++) {
        if (start_child(out, ready) != 0) return 1;
        atomic_store(&s_finished, false);
        double t0 = now_s();
        gui_cc_record_request_stop();
        pthread_t t;
        if (pthread_create(&t, NULL, finish_thread, NULL) != 0) { perror("pthread_create"); return 1; }
        /* Report at the SIGTERM: the bad path sends the group SIGKILL 2 s later. */
        while (!atomic_load(&s_finished) && !s_got_term) {
            gui_cc_record_poll();
            nap_us(200);
        }
        if (!s_got_term) pthread_join(t, NULL);
        if (check_stop("a stop while the frame loop polls", now_s() - t0) != 0) return 1;
    }

    /* A child something else already reaped: gone, so not waited for or signalled. */
    if (start_child(out, ready) != 0) return 1;
    int pid = gui_cc_record_get_status().child_pid;
    kill(pid, SIGKILL);
    waitpid(pid, NULL, 0);
    double t0 = now_s();
    gui_cc_record_finish();
    if (check_stop("finishing a child that was already reaped", now_s() - t0) != 0) return 1;

    /* A child that dies unasked is still poll()'s to report. */
    if (start_child(out, ready) != 0) return 1;
    kill(gui_cc_record_get_status().child_pid, SIGKILL);
    double deadline = now_s() + STOP_LIMIT_S;
    while (gui_cc_record_is_running() && now_s() < deadline) {
        gui_cc_record_poll();
        nap_us(2000);
    }
    if (gui_cc_record_is_running() || !gui_cc_record_get_status().error) {
        printf("FAIL: poll() did not report a caption child that died on its own\n");
        return 1;
    }
    printf("PASS: only finish() reaps a stopping caption child\n");
    return 0;
}

int main(void)
{
    char dir[] = "/tmp/misrc_cc_stop_XXXXXX";
    if (!mkdtemp(dir)) { perror("mkdtemp"); return 1; }
    char stub[256], ready[256], out[256], log[300];
    snprintf(stub, sizeof(stub), "%s/ffmpeg", dir);
    snprintf(ready, sizeof(ready), "%s/ready", dir);
    snprintf(out, sizeof(out), "%s/captions.scc", dir);
    snprintf(log, sizeof(log), "%s.ffmpeg.log", out);

    /* Slow to quit, like an ffmpeg blocked on a stalled VBI node, and exits 255
     * on SIGINT as ffmpeg does. */
    FILE *f = fopen(stub, "w");
    if (!f) { perror("fopen stub"); return 1; }
    fprintf(f, "#!/bin/sh\n"
               "trap 'sleep 0.3; exit 255' INT\n"
               ": > '%s'\n"
               ": > '%s'\n"
               "while :; do sleep 0.05; done\n", out, ready);
    fclose(f);
    chmod(stub, 0755);

    fflush(stdout);
    int rc = 1;
    pid_t pid = fork();
    if (pid == 0) {
        if (setsid() < 0) { perror("setsid"); _exit(1); }
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_handler = on_term;
        sigaction(SIGTERM, &sa, NULL);
        gui_cc_record_set_ffmpeg(stub);
        rc = run(out, ready);
        fflush(stdout);
        _exit(rc);
    }
    int wstatus = 0;
    if (pid < 0 || waitpid(pid, &wstatus, 0) != pid) perror("fork/waitpid");
    else rc = WIFEXITED(wstatus) ? WEXITSTATUS(wstatus) : 1;

    unlink(stub); unlink(ready); unlink(out); unlink(log); rmdir(dir);
    return rc;
}
