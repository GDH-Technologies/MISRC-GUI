#ifndef GUI_STREAM_SYNC_H
#define GUI_STREAM_SYNC_H

/* How far a recording's audio files start from its RF files, in content time.
 *
 * The record press latches the RF and audio ring cursors within microseconds
 * of each other, but the two cursors do not hold equally fresh content. The
 * cxadc driver hands RF out in 2 MiB page groups (~52 ms at 40 MB/s), so the
 * newest RF byte at the latch was captured up to one release period earlier,
 * while the newest audio frame is about a millisecond old. A tool that maps
 * audio sample 0 to RF sample 0 (an RF decode's audio alignment) carries
 * that gap for the whole recording. This module measures it.
 *
 * Each producer logs anchors: (ring index, CLOCK_MONOTONIC ns) pairs whose
 * content time is known.
 *  - RF: a card read that blocked until the driver released the next page
 *    group completes within microseconds of the release, and the released
 *    block ends on a known byte of the fd's grid.
 *  - Audio: ALSA's status after each read gives a monotonic timestamp of the
 *    hardware pointer and the frames still unread at that instant.
 * An index is a "boundary": the anchor says that ring entries [0, index) had
 * been captured at t_ns. The record start names each stream's first recorded
 * ring index. Every anchor taken after it projects that index's time with the
 * stream's nominal rate (both rates come from one clock generator); the median
 * of the projections is the estimate and their median absolute deviation is
 * its jitter.
 *
 * Threads: each stream has one producer (its capture thread), which owns the
 * anchor window and publishes a generation-stamped count. Marks are made on
 * the record-start thread, the result is read on the finalize thread. */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef enum {
    GUI_STREAM_SYNC_RF = 0,
    GUI_STREAM_SYNC_AUDIO = 1,
    GUI_STREAM_SYNC_STREAM_COUNT
} gui_stream_sync_stream_t;

/* Anchors kept per recording: ~3.4 s of RF releases, ~2 s of 1 ms audio reads. */
#define GUI_STREAM_SYNC_RF_WINDOW 64
#define GUI_STREAM_SYNC_AUDIO_WINDOW 2048
/* Fewer anchors than this and the stream is not estimated. */
#define GUI_STREAM_SYNC_RF_MIN_ANCHORS 8
#define GUI_STREAM_SYNC_AUDIO_MIN_ANCHORS 64

typedef struct {
    uint64_t index; /* ring entries [0, index) were captured ... */
    int64_t t_ns;   /* ... by this CLOCK_MONOTONIC time */
} gui_stream_sync_anchor_t;

typedef struct {
    bool measured;              /* this recording armed the measurement at all */
    bool usable;                /* audio_minus_rf_* hold an estimate */
    const char *reason;         /* why not usable (static text), else NULL */
    int64_t audio_minus_rf_ns;  /* > 0: the audio's first frame is LATER content */
    int64_t audio_minus_rf_audio_samples; /* the same, in audio frames (rounded) */
    uint32_t rf_rate_hz;
    uint32_t audio_rate_hz;
    uint32_t rf_anchors;
    uint32_t audio_anchors;
    int64_t rf_jitter_ns;
    int64_t audio_jitter_ns;
    const char *rf_method;      /* "release_crossing" */
    const char *audio_method;   /* "alsa_htstamp", "clock", "mixed" or "none" */
} gui_stream_sync_result_t;

/* --- Pure helpers (no state; unit-tested) ------------------------------- */

/* Content time of ring index `first`, the median of every anchor's
 * projection at `rate_hz`; *jitter_ns is their median absolute deviation.
 * Anchors more than ten minutes of samples from `first` are ignored. False
 * when no anchor projects. */
bool gui_stream_sync_estimate(const gui_stream_sync_anchor_t *anchors, size_t count,
                              uint64_t first, uint32_t rate_hz,
                              int64_t *t_first_ns, int64_t *jitter_ns);

/* Ring index of the entry at cursor `tail` of a single-producer ring whose
 * tail was `tail_at_reset` when its bytes_written counter was zeroed and
 * which has committed `bytes_written` bytes since (read BEFORE `tail`, so the
 * tail may be ahead by the blocks committed in between). Cursors wrap at
 * twice `ring_size`. False when the two disagree by more than a few blocks or
 * the position is not a whole `unit_bytes` entry. */
bool gui_stream_sync_ring_index(size_t tail, size_t tail_at_reset, uint64_t bytes_written,
                                size_t ring_size, size_t unit_bytes, uint64_t *index_out);

/* The release frontier a blocking read saw when it returned. A read that
 * starts at fd byte `start` and returns `count` bytes waits, if it waits at
 * all, at the first grid boundary (a multiple of `release_bytes`) at or
 * after `start`, then copies on to fill the request once the driver
 * releases the next group: so at its return, bytes [0, boundary +
 * release_bytes) had been captured. False when no boundary lies inside the
 * read (it cannot have waited for a release), or release_bytes is 0. */
bool gui_stream_sync_release_frontier(uint64_t start, uint64_t count, uint64_t release_bytes,
                                      uint64_t *frontier_out);

/* x * 1e9 / rate_hz, rounded to nearest, without overflowing for any
 * |x| up to ten minutes of samples. */
int64_t gui_stream_sync_samples_to_ns(int64_t samples, uint32_t rate_hz);

/* CLOCK_MONOTONIC in ns (0 where the platform has none). */
int64_t gui_stream_sync_now_ns(void);

/* --- Capture lifecycle ---------------------------------------------------- */

/* Before the producers start. The audio ring's tail and size let the record
 * start turn its latched cursor into an absolute frame index (one producer,
 * bytes_written zeroed while it was stopped). */
void gui_stream_sync_begin_capture(uint32_t rf_rate_hz, uint32_t audio_rate_hz,
                                   size_t audio_ring_tail, size_t audio_ring_size,
                                   size_t audio_frame_bytes);
/* After the producers stop. Anchors stop; a result can still be read. */
void gui_stream_sync_end_capture(void);

/* --- Producers (their own thread only) ----------------------------------- */

void gui_stream_sync_note_anchor(gui_stream_sync_stream_t stream, uint64_t index, int64_t t_ns);
/* Audio anchors come with how their time was taken: ALSA's hardware
 * timestamp (true) or the clock read after the status call (false). */
void gui_stream_sync_note_audio_anchor(uint64_t index, int64_t t_ns, bool hw_timestamp);
/* Ring entries were lost (a dropped write, an overrun): the window that is
 * filling cannot be trusted. */
void gui_stream_sync_note_discontinuity(gui_stream_sync_stream_t stream);

/* --- Record start (one thread) ------------------------------------------- */

/* Opens a recording's measurement. `from_ring`: the RF files start at ring
 * sample `first_ring_sample` (the extract thread's bounded start); otherwise
 * the recording is not measured. Call before the audio mark. */
void gui_stream_sync_mark_rf_start(bool from_ring, uint64_t first_ring_sample);
/* The audio ring cursor the WAV files start at, with the ring's
 * bytes_written read just before it. */
void gui_stream_sync_mark_audio_start(size_t ring_tail, uint64_t bytes_written_before_tail);

/* --- Finalize ------------------------------------------------------------- */

/* The current recording's measurement. */
void gui_stream_sync_result(gui_stream_sync_result_t *out);

#endif
