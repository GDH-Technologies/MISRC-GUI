/*
 * Unit harness for the audio-vs-RF start skew (gui_stream_sync.c): the
 * sample/time conversion, the ring-cursor-to-frame mapping, the median
 * projection, and whole recordings driven through the producer and record
 * start API with a known skew.
 */
#include "../misrc_gui/output/gui_stream_sync.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "line %d: %s failed\n", __LINE__, #condition); \
        return 1; \
    } \
} while (0)

#define RF_RATE 40000000u
#define AUDIO_RATE 46875u
#define RELEASE_SAMPLES (2u * 1024u * 1024u) /* 8-bit: one 2 MiB release */
#define AUDIO_FRAME_BYTES 12u
#define AUDIO_RING_BYTES (AUDIO_FRAME_BYTES * 65536u)

static int64_t llabs64(int64_t v) { return v < 0 ? -v : v; }

static int test_samples_to_ns(void)
{
    CHECK(gui_stream_sync_samples_to_ns(RF_RATE, RF_RATE) == 1000000000LL);
    CHECK(gui_stream_sync_samples_to_ns(-(int64_t)RF_RATE, RF_RATE) == -1000000000LL);
    CHECK(gui_stream_sync_samples_to_ns(1, AUDIO_RATE) == 21333);   /* 21333.33 */
    CHECK(gui_stream_sync_samples_to_ns(2, AUDIO_RATE) == 42667);   /* 42666.67 */
    CHECK(gui_stream_sync_samples_to_ns(-2, AUDIO_RATE) == -42667);
    /* Ten minutes at 40 MHz overflows a plain x * 1e9. */
    CHECK(gui_stream_sync_samples_to_ns(600LL * RF_RATE, RF_RATE) == 600000000000LL);
    CHECK(gui_stream_sync_samples_to_ns(5, 0) == 0);
    return 0;
}

static int test_ring_index(void)
{
    uint64_t index = 0;
    const size_t size = AUDIO_RING_BYTES;
    /* Nothing committed after bytes_written was read. */
    CHECK(gui_stream_sync_ring_index(1200, 0, 1200, size, 12, &index) && index == 100);
    /* The tail moved one 48-frame block past bytes_written. */
    CHECK(gui_stream_sync_ring_index(1200 + 576, 0, 1200, size, 12, &index) && index == 148);
    /* A non-zero tail at reset, and cursors that wrapped twice the size. */
    const size_t tail0 = 2 * size - 24;
    const uint64_t written = 5u * size + 36u;
    const size_t tail = (size_t)((tail0 + written) % (2u * size));
    CHECK(gui_stream_sync_ring_index(tail, tail0, written, size, 12, &index));
    CHECK(index == written / 12);
    /* Ahead by a whole ring cannot be told from a wrap. */
    CHECK(!gui_stream_sync_ring_index((size_t)((1200 + size) % (2 * size)), 0, 1200, size, 12, &index));
    /* Not on a frame boundary. */
    CHECK(!gui_stream_sync_ring_index(1201, 0, 1200, size, 12, &index));
    /* Cursor outside its span. */
    CHECK(!gui_stream_sync_ring_index(2 * size, 0, 0, size, 12, &index));
    return 0;
}

static int test_release_frontier(void)
{
    const uint64_t rel = 2u * 1024u * 1024u, chunk = 65536u;
    uint64_t f = 0;
    /* A read on the grid waits at its start. */
    CHECK(gui_stream_sync_release_frontier(3 * rel, chunk, rel, &f) && f == 4 * rel);
    /* The capture case: the probes and the sync leave the fd off the 64 KiB
     * grid, so the read that catches up starts just before the boundary,
     * waits there and fills the rest from the next release. */
    CHECK(gui_stream_sync_release_frontier(3 * rel - 1234, chunk, rel, &f) && f == 4 * rel);
    CHECK(gui_stream_sync_release_frontier(3 * rel - chunk + 1, chunk, rel, &f) && f == 4 * rel);
    /* No boundary inside the read: it cannot have waited for a release. */
    CHECK(!gui_stream_sync_release_frontier(3 * rel - chunk, chunk, rel, &f));
    CHECK(!gui_stream_sync_release_frontier(3 * rel + 1, chunk, rel, &f));
    CHECK(!gui_stream_sync_release_frontier(5, 0, rel, &f));
    CHECK(!gui_stream_sync_release_frontier(5, chunk, 0, &f));
    return 0;
}

static int test_estimate(void)
{
    /* Anchors on the exact line t = 5 s + (n - 1000) / rate, every
     * 2 MiB, delivered 0..40 us late, plus two wild ones. */
    gui_stream_sync_anchor_t a[20];
    const int64_t t0 = 5000000000LL;
    const uint64_t first = 1000;
    for (size_t i = 0; i < 18; ++i) {
        a[i].index = first + (i + 1) * (uint64_t)RELEASE_SAMPLES;
        a[i].t_ns = t0 + gui_stream_sync_samples_to_ns((int64_t)((i + 1) * RELEASE_SAMPLES), RF_RATE) +
                    (int64_t)((i * 7919u) % 40u) * 1000;
    }
    a[18].index = first + 19u * RELEASE_SAMPLES;
    a[18].t_ns = t0 + 900000000LL; /* a scheduling stall: very late */
    a[19].index = first + 20u * RELEASE_SAMPLES;
    a[19].t_ns = t0 - 300000000LL;
    int64_t t_first = 0, jitter = 0;
    CHECK(gui_stream_sync_estimate(a, 20, first, RF_RATE, &t_first, &jitter));
    CHECK(llabs64(t_first - t0) <= 40000);
    CHECK(jitter <= 40000);
    /* Projection runs both ways: the same anchors locate an earlier sample. */
    CHECK(gui_stream_sync_estimate(a, 18, first + RF_RATE, RF_RATE, &t_first, NULL));
    CHECK(llabs64(t_first - (t0 + 1000000000LL)) <= 40000);
    /* Anchors more than ten minutes away do not count. */
    gui_stream_sync_anchor_t far = {.index = first + 700ull * RF_RATE, .t_ns = t0};
    CHECK(!gui_stream_sync_estimate(&far, 1, first, RF_RATE, &t_first, &jitter));
    CHECK(!gui_stream_sync_estimate(a, 0, first, RF_RATE, &t_first, &jitter));
    return 0;
}

/* A synthetic capture: RF content sample n was captured at
 * rf_t0 + n / RF_RATE; audio frame m at audio_t0 + m / AUDIO_RATE. */
typedef struct {
    int64_t rf_t0;
    int64_t audio_t0;
    uint64_t rf_fd_samples;   /* the RF producer's frontier */
    uint64_t audio_frames;    /* frames the audio producer committed */
    size_t audio_tail0;
} capture_t;

static void capture_begin(capture_t *c, int64_t rf_t0, int64_t audio_t0)
{
    memset(c, 0, sizeof(*c));
    c->rf_t0 = rf_t0;
    c->audio_t0 = audio_t0;
    c->audio_tail0 = 2 * AUDIO_RING_BYTES - 12 * 7; /* any cursor */
    gui_stream_sync_begin_capture(RF_RATE, AUDIO_RATE, c->audio_tail0, AUDIO_RING_BYTES,
                                  AUDIO_FRAME_BYTES);
}

static size_t capture_audio_tail(const capture_t *c)
{
    return (size_t)((c->audio_tail0 + c->audio_frames * AUDIO_FRAME_BYTES) % (2 * AUDIO_RING_BYTES));
}

/* One RF release crossing: the frontier moves 2 MiB, seen up to 30 us late. */
static void capture_rf_release(capture_t *c, unsigned k)
{
    c->rf_fd_samples += RELEASE_SAMPLES;
    int64_t t = c->rf_t0 + gui_stream_sync_samples_to_ns((int64_t)c->rf_fd_samples, RF_RATE) +
                (int64_t)((k * 2654435761u) % 30000u);
    gui_stream_sync_note_anchor(GUI_STREAM_SYNC_RF, c->rf_fd_samples, t);
}

/* One 48-frame audio read; ALSA's timestamp lags the hardware pointer by up
 * to one 1 ms URB, and `avail` frames are still in its buffer. */
static void capture_audio_read(capture_t *c, unsigned k, bool hw)
{
    c->audio_frames += 48;
    const uint64_t avail = 24 + (k * 7u) % 48u;
    const uint64_t boundary = c->audio_frames + avail;
    int64_t t = c->audio_t0 + gui_stream_sync_samples_to_ns((int64_t)boundary, AUDIO_RATE) +
                (int64_t)((k * 40503u) % 1000u) * 1000;
    gui_stream_sync_note_audio_anchor(boundary, t, hw);
}

/* Run the producers for `rf_releases` RF periods with ~1 ms audio reads. */
static void capture_run(capture_t *c, unsigned rf_releases, bool hw)
{
    for (unsigned r = 0; r < rf_releases; ++r) {
        capture_rf_release(c, r);
        for (unsigned k = 0; k < 51; ++k) capture_audio_read(c, r * 51 + k, hw);
    }
}

/* Record start: the RF latch at the RF ring's newest sample (the frontier),
 * the audio latch at the audio ring's tail. */
static void capture_record_start(capture_t *c)
{
    gui_stream_sync_mark_rf_start(true, c->rf_fd_samples);
    const uint64_t bw = c->audio_frames * AUDIO_FRAME_BYTES;
    gui_stream_sync_mark_audio_start(capture_audio_tail(c), bw);
}

static int expect_skew(const capture_t *c, uint64_t rf_first, uint64_t audio_first,
                       gui_stream_sync_result_t *r)
{
    const int64_t want = (c->audio_t0 + gui_stream_sync_samples_to_ns((int64_t)audio_first, AUDIO_RATE)) -
                         (c->rf_t0 + gui_stream_sync_samples_to_ns((int64_t)rf_first, RF_RATE));
    gui_stream_sync_result(r);
    CHECK(r->measured);
    if (!r->usable) fprintf(stderr, "unusable: %s\n", r->reason ? r->reason : "?");
    CHECK(r->usable);
    CHECK(r->reason == NULL);
    /* The audio timestamp jitter is 0..1 ms late: the median lands mid-way. */
    CHECK(llabs64(r->audio_minus_rf_ns - want - 500000) <= 150000);
    CHECK(r->rf_jitter_ns <= 30000);
    CHECK(r->audio_jitter_ns <= 500000);
    const int64_t samples = (r->audio_minus_rf_ns * (int64_t)AUDIO_RATE +
                             (r->audio_minus_rf_ns >= 0 ? 500000000LL : -500000000LL)) / 1000000000LL;
    CHECK(r->audio_minus_rf_audio_samples == samples);
    CHECK(strcmp(r->rf_method, "release_crossing") == 0);
    return 0;
}

static int test_recordings(void)
{
    capture_t c;
    gui_stream_sync_result_t r;

    /* The audio ADC started 37 ms after the RF one: at the same instant the
     * audio cursor holds content 37 ms newer per sample index. */
    capture_begin(&c, 1000000000LL, 1037000000LL);
    capture_run(&c, 20, true);
    uint64_t rf_first = c.rf_fd_samples, audio_first = c.audio_frames;
    capture_record_start(&c);
    capture_run(&c, 70, true);
    if (expect_skew(&c, rf_first, audio_first, &r)) return 1;
    CHECK(strcmp(r.audio_method, "alsa_htstamp") == 0);
    CHECK(r.rf_anchors == GUI_STREAM_SYNC_RF_WINDOW);
    CHECK(r.audio_anchors == GUI_STREAM_SYNC_AUDIO_WINDOW);

    /* A second recording in the same capture uses only its own anchors. */
    capture_run(&c, 5, true);
    rf_first = c.rf_fd_samples;
    audio_first = c.audio_frames;
    capture_record_start(&c);
    capture_run(&c, 40, false);
    if (expect_skew(&c, rf_first, audio_first, &r)) return 1;
    CHECK(strcmp(r.audio_method, "clock") == 0);
    CHECK(r.rf_anchors == 40);
    gui_stream_sync_end_capture();

    /* Audio content earlier than RF: a negative skew. */
    capture_begin(&c, 2000000000LL, 1940000000LL);
    capture_run(&c, 3, true);
    rf_first = c.rf_fd_samples;
    audio_first = c.audio_frames;
    capture_record_start(&c);
    capture_run(&c, 30, true);
    if (expect_skew(&c, rf_first, audio_first, &r)) return 1;
    CHECK(r.audio_minus_rf_ns < 0);
    gui_stream_sync_end_capture();
    return 0;
}

static int test_unusable(void)
{
    capture_t c;
    gui_stream_sync_result_t r;

    /* RF lost samples while the window was filling. */
    capture_begin(&c, 0, 0);
    capture_run(&c, 2, true);
    capture_record_start(&c);
    capture_run(&c, 5, true);
    gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_RF);
    capture_run(&c, 20, true);
    gui_stream_sync_result(&r);
    CHECK(r.measured && !r.usable);
    CHECK(strstr(r.reason, "RF") != NULL);

    /* A loss after both windows filled leaves the estimate alone. */
    uint64_t rf_first = c.rf_fd_samples, audio_first = c.audio_frames;
    capture_record_start(&c);
    capture_run(&c, 70, true);
    gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_RF);
    gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_AUDIO);
    if (expect_skew(&c, rf_first, audio_first, &r)) return 1;

    /* An audio overrun during the window. */
    capture_record_start(&c);
    capture_run(&c, 1, true);
    gui_stream_sync_note_discontinuity(GUI_STREAM_SYNC_AUDIO);
    capture_run(&c, 20, true);
    gui_stream_sync_result(&r);
    CHECK(!r.usable && strstr(r.reason, "audio") != NULL);

    /* Too short a recording. */
    capture_record_start(&c);
    capture_run(&c, 3, true);
    gui_stream_sync_result(&r);
    CHECK(r.measured && !r.usable && strcmp(r.reason, "too few RF anchors") == 0);

    /* No audio mark (no audio outputs). */
    gui_stream_sync_mark_rf_start(true, c.rf_fd_samples);
    capture_run(&c, 20, true);
    gui_stream_sync_result(&r);
    CHECK(!r.usable && strcmp(r.reason, "the audio start was not marked") == 0);

    /* The audio cursor is not on a frame of its counter. */
    gui_stream_sync_mark_rf_start(true, c.rf_fd_samples);
    gui_stream_sync_mark_audio_start(capture_audio_tail(&c) + 6, c.audio_frames * AUDIO_FRAME_BYTES);
    gui_stream_sync_result(&r);
    CHECK(!r.usable && strstr(r.reason, "audio start cursor") != NULL);

    /* RF files not written from the ring (direct taps): not measured. */
    gui_stream_sync_mark_rf_start(false, 0);
    gui_stream_sync_mark_audio_start(capture_audio_tail(&c), c.audio_frames * AUDIO_FRAME_BYTES);
    capture_run(&c, 20, true);
    gui_stream_sync_result(&r);
    CHECK(!r.measured && !r.usable);
    gui_stream_sync_end_capture();

    /* A recording on a capture that does not measure. */
    gui_stream_sync_mark_rf_start(true, 0);
    gui_stream_sync_mark_audio_start(0, 0);
    gui_stream_sync_note_anchor(GUI_STREAM_SYNC_RF, RELEASE_SAMPLES, 1);
    gui_stream_sync_result(&r);
    CHECK(!r.measured && !r.usable && r.reason != NULL);
    return 0;
}

int main(void)
{
    if (test_samples_to_ns()) return 1;
    if (test_ring_index()) return 1;
    if (test_release_frontier()) return 1;
    if (test_estimate()) return 1;
    if (test_recordings()) return 1;
    if (test_unusable()) return 1;
    printf("gui_stream_sync: all checks passed\n");
    return 0;
}
