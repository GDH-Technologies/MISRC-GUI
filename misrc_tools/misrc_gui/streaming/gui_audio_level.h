/*
 * MISRC GUI - dongle audio level probe (fork-only)
 *
 * The USB Reference Video dialog shows a live level for the dongle's audio so
 * an operator can see the camcorder is feeding sound before a tape starts.
 *
 * The GUI process never opens ALSA (project rule, guarded): a small ffmpeg
 * child opens the same pinned dsnoop device the reference recording uses, runs
 * astats and prints the peak level, and this module reads that from a pipe.
 * dsnoop exists so several consumers can share the card, but each extra opener
 * costs buffer headroom the dongle has little of, so the caller starts the
 * probe only while the dialog is open and nothing else is using the card.
 *
 * Everything is polled from the UI thread: no threads, no locks.
 */
#ifndef GUI_AUDIO_LEVEL_H
#define GUI_AUDIO_LEVEL_H

#include <stdbool.h>

typedef enum {
    AUDIO_LEVEL_IDLE = 0,    /* not asked to run */
    AUDIO_LEVEL_STARTING,    /* child spawned, no reading yet */
    AUDIO_LEVEL_LIVE,        /* a reading arrived in the last second */
    AUDIO_LEVEL_STALE,       /* running but silent for >1 s (no data) */
    AUDIO_LEVEL_FAILED,      /* child exited; `note` says why */
} audio_level_state_t;

typedef struct {
    audio_level_state_t state;
    float peak_db;           /* dBFS of the latest window, -90..0 */
    char  note[96];          /* why FAILED, else "" */
} audio_level_status_t;

/* True when `device` looks like an ALSA PCM name: dsnoop, hw, plughw, default
 * or sysdefault, optionally followed by ":" and [A-Za-z0-9_=,.-] only. The
 * device name comes from a setting a net peer can write, and it ends up as an
 * ffmpeg argument, so anything else (a lavfi graph, a path, a URL) is refused. */
bool gui_audio_level_device_ok(const char *device);

/* Ask for a probe on `device` (an ffmpeg ALSA device name, e.g. the pinned
 * "dsnoop:CARD=..."), or stop it with "" / NULL. Idempotent: calling every
 * frame with the same device is free. Anything that is not an ALSA PCM name
 * (see gui_audio_level_device_ok) fails the probe with a note and starts
 * nothing. A failed probe is retried no sooner than every 3 s. */
void gui_audio_level_want(const char *device);

/* Read the pipe, reap the child, update the status. Call once per frame. */
void gui_audio_level_poll(void);

audio_level_status_t gui_audio_level_status(void);

/* Pure: one line of ametadata output. True when it carries a peak reading;
 * "-inf" (digital silence) reads as -90. No device access, any platform. */
bool gui_audio_level_parse_line(const char *line, float *peak_db);

/* Pure: 0..1 meter fill for a dBFS reading (-60 dB empty, 0 dB full). */
float gui_audio_level_fill(float peak_db);

/* --audio-level-test <device|lavfi:graph> [secs]: run the probe headless and
 * print "[AUTO] level: <dB>" lines. Exit 0 when at least one reading arrived,
 * 1 otherwise, 2 on bad usage. */
int gui_audio_level_test_main(const char *device, int seconds);

/* --audio-level-selftest: the parser and the meter fill. */
int gui_audio_level_selftest_main(void);

#endif /* GUI_AUDIO_LEVEL_H */
