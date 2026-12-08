#include "gui_stream_sync.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <time.h>
#endif

#define NS_PER_S 1000000000LL
/* Anchors farther than this from the first recorded sample do not project. */
#define PROJECTION_LIMIT_S 600

/* --- Pure helpers ------------------------------------------------------- */

int64_t gui_stream_sync_samples_to_ns(int64_t samples, uint32_t rate_hz)
{
    if (!rate_hz) return 0;
    const bool negative = samples < 0;
    uint64_t magnitude = negative ? (uint64_t)0 - (uint64_t)samples : (uint64_t)samples;
    /* Split so neither product overflows: q * 1e9 stays below 2^63 for any
     * magnitude this module meets, and r * 1e9 < 2^32 * 1e9 < 2^63. */
    uint64_t q = magnitude / rate_hz;
    uint64_t r = magnitude % rate_hz;
    uint64_t ns = q * (uint64_t)NS_PER_S + (r * (uint64_t)NS_PER_S + rate_hz / 2) / rate_hz;
    return negative ? -(int64_t)ns : (int64_t)ns;
}

static int compare_i64(const void *a, const void *b)
{
    int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
    return (x > y) - (x < y);
}

/* Median of v[0..n), n > 0; sorts v. An even count averages the middle
 * pair (rounded toward negative infinity, so the result stays an integer). */
static int64_t median_i64(int64_t *v, size_t n)
{
    qsort(v, n, sizeof(*v), compare_i64);
    if (n & 1) return v[n / 2];
    int64_t lo = v[n / 2 - 1], hi = v[n / 2];
    return lo + (hi - lo) / 2;
}

bool gui_stream_sync_estimate(const gui_stream_sync_anchor_t *anchors, size_t count,
                              uint64_t first, uint32_t rate_hz,
                              int64_t *t_first_ns, int64_t *jitter_ns)
{
    if (!anchors || !count || !rate_hz) return false;
    int64_t *proj = (int64_t *)malloc(count * sizeof(*proj));
    if (!proj) return false;
    const uint64_t limit = (uint64_t)rate_hz * PROJECTION_LIMIT_S;
    size_t n = 0;
    for (size_t i = 0; i < count; ++i) {
        const uint64_t index = anchors[i].index;
        const uint64_t distance = index > first ? index - first : first - index;
        if (distance > limit) continue;
        /* index samples after first were captured by t, so first was
         * captured (index - first) sample periods earlier. */
        const int64_t back = gui_stream_sync_samples_to_ns(
            index > first ? (int64_t)distance : -(int64_t)distance, rate_hz);
        proj[n++] = anchors[i].t_ns - back;
    }
    if (!n) {
        free(proj);
        return false;
    }
    const int64_t median = median_i64(proj, n);
    for (size_t i = 0; i < n; ++i) {
        const int64_t d = proj[i] - median;
        proj[i] = d < 0 ? -d : d;
    }
    const int64_t mad = median_i64(proj, n);
    free(proj);
    if (t_first_ns) *t_first_ns = median;
    if (jitter_ns) *jitter_ns = mad;
    return true;
}

bool gui_stream_sync_ring_index(size_t tail, size_t tail_at_reset, uint64_t bytes_written,
                                size_t ring_size, size_t unit_bytes, uint64_t *index_out)
{
    if (!ring_size || !unit_bytes) return false;
    const uint64_t span = (uint64_t)ring_size * 2u;
    if (tail >= span || tail_at_reset >= span) return false;
    /* Both sides modulo the cursor span: where the tail is, and where it
     * would be had nothing been committed after bytes_written was read. */
    const uint64_t at = ((uint64_t)tail + span - tail_at_reset) % span;
    const uint64_t expected = bytes_written % span;
    const uint64_t ahead = (at + span - expected) % span;
    if (ahead >= ring_size) return false;
    const uint64_t byte_index = bytes_written + ahead;
    if (byte_index % unit_bytes) return false;
    if (index_out) *index_out = byte_index / unit_bytes;
    return true;
}

bool gui_stream_sync_release_frontier(uint64_t start, uint64_t count, uint64_t release_bytes,
                                      uint64_t *frontier_out)
{
    if (!release_bytes || !count) return false;
    const uint64_t boundary = (start + release_bytes - 1) / release_bytes * release_bytes;
    /* The read waits at the boundary only with bytes still to copy. */
    if (boundary >= start + count) return false;
    if (frontier_out) *frontier_out = boundary + release_bytes;
    return true;
}

int64_t gui_stream_sync_now_ns(void)
{
#if defined(_WIN32)
    return 0;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (int64_t)ts.tv_sec * NS_PER_S + ts.tv_nsec;
#endif
}

/* --- Anchor windows ----------------------------------------------------- */

/* One window per stream. The record start asks for a new generation; the
 * producer notices on its next call, restarts the window and appends until
 * it is full, publishing (generation << 32 | count) after each entry. A
 * reader that sees its generation published may read that many entries: the
 * producer never rewrites them until the next record start asks again. */
typedef struct {
    gui_stream_sync_anchor_t *entries;
    uint8_t *hw;                      /* audio: entry's time is ALSA's */
    uint32_t capacity;
    atomic_uint request_generation;   /* record start -> producer */
    uint32_t producer_generation;     /* producer only */
    uint32_t producer_count;          /* producer only */
    atomic_uint_fast64_t published;  /* producer -> reader */
    atomic_uint discontinuity_generation;
} anchor_window_t;

static gui_stream_sync_anchor_t s_rf_entries[GUI_STREAM_SYNC_RF_WINDOW];
static gui_stream_sync_anchor_t s_audio_entries[GUI_STREAM_SYNC_AUDIO_WINDOW];
static uint8_t s_audio_hw[GUI_STREAM_SYNC_AUDIO_WINDOW];

static anchor_window_t s_windows[GUI_STREAM_SYNC_STREAM_COUNT] = {
    [GUI_STREAM_SYNC_RF] = {.entries = s_rf_entries, .capacity = GUI_STREAM_SYNC_RF_WINDOW},
    [GUI_STREAM_SYNC_AUDIO] = {.entries = s_audio_entries, .hw = s_audio_hw,
                               .capacity = GUI_STREAM_SYNC_AUDIO_WINDOW},
};

static atomic_bool s_capture_active;
static atomic_uint s_rf_rate_hz;
static atomic_uint s_audio_rate_hz;
static size_t s_audio_tail_at_reset;
static size_t s_audio_ring_size;
static size_t s_audio_frame_bytes;

/* The current recording's marks. A mark is only taken while a capture that
 * measures is running; 0 generation = not marked. */
static atomic_uint s_rf_mark_generation;
static atomic_uint s_audio_mark_generation;
static atomic_uint_fast64_t s_rf_first;
static atomic_uint_fast64_t s_audio_first;
static atomic_bool s_audio_mark_failed;
static atomic_bool s_recording_measured;

static anchor_window_t *window_for(gui_stream_sync_stream_t stream)
{
    return (unsigned)stream < GUI_STREAM_SYNC_STREAM_COUNT ? &s_windows[stream] : NULL;
}

/* Producer side: follow a newly requested generation. */
static void producer_sync(anchor_window_t *w)
{
    const uint32_t requested = atomic_load_explicit(&w->request_generation, memory_order_acquire);
    if (requested == w->producer_generation) return;
    w->producer_generation = requested;
    w->producer_count = 0;
    atomic_store_explicit(&w->published, (uint64_t)requested << 32, memory_order_release);
}

static void producer_append(anchor_window_t *w, uint64_t index, int64_t t_ns, bool hw)
{
    producer_sync(w);
    if (w->producer_count >= w->capacity) return;
    w->entries[w->producer_count].index = index;
    w->entries[w->producer_count].t_ns = t_ns;
    if (w->hw) w->hw[w->producer_count] = hw ? 1 : 0;
    w->producer_count++;
    atomic_store_explicit(&w->published,
                          ((uint64_t)w->producer_generation << 32) | w->producer_count,
                          memory_order_release);
}

void gui_stream_sync_note_anchor(gui_stream_sync_stream_t stream, uint64_t index, int64_t t_ns)
{
    anchor_window_t *w = window_for(stream);
    if (!w || !t_ns || !atomic_load_explicit(&s_capture_active, memory_order_relaxed)) return;
    producer_append(w, index, t_ns, false);
}

void gui_stream_sync_note_audio_anchor(uint64_t index, int64_t t_ns, bool hw_timestamp)
{
    anchor_window_t *w = &s_windows[GUI_STREAM_SYNC_AUDIO];
    if (!t_ns || !atomic_load_explicit(&s_capture_active, memory_order_relaxed)) return;
    producer_append(w, index, t_ns, hw_timestamp);
}

void gui_stream_sync_note_discontinuity(gui_stream_sync_stream_t stream)
{
    anchor_window_t *w = window_for(stream);
    if (!w) return;
    producer_sync(w);
    /* A loss after the window filled does not touch its anchors; a loss
     * before it filled breaks the index-to-time line they lie on. */
    if (w->producer_count < w->capacity)
        atomic_store(&w->discontinuity_generation, w->producer_generation);
}

/* --- Lifecycle ---------------------------------------------------------- */

void gui_stream_sync_begin_capture(uint32_t rf_rate_hz, uint32_t audio_rate_hz,
                                   size_t audio_ring_tail, size_t audio_ring_size,
                                   size_t audio_frame_bytes)
{
    atomic_store(&s_rf_rate_hz, rf_rate_hz);
    atomic_store(&s_audio_rate_hz, audio_rate_hz);
    s_audio_tail_at_reset = audio_ring_tail;
    s_audio_ring_size = audio_ring_size;
    s_audio_frame_bytes = audio_frame_bytes;
    atomic_store(&s_capture_active, true);
}

void gui_stream_sync_end_capture(void)
{
    atomic_store(&s_capture_active, false);
}

static uint32_t next_generation(anchor_window_t *w)
{
    uint32_t g = atomic_load(&w->request_generation) + 1u;
    if (!g) g = 1u; /* 0 means "never marked" */
    atomic_store_explicit(&w->request_generation, g, memory_order_release);
    return g;
}

void gui_stream_sync_mark_rf_start(bool from_ring, uint64_t first_ring_sample)
{
    /* The RF mark opens a recording: clear the audio one, which follows. */
    atomic_store(&s_audio_mark_generation, 0u);
    atomic_store(&s_audio_mark_failed, false);
    const bool active = atomic_load(&s_capture_active) && from_ring;
    atomic_store(&s_recording_measured, active);
    if (!active) {
        atomic_store(&s_rf_mark_generation, 0u);
        return;
    }
    atomic_store(&s_rf_first, first_ring_sample);
    atomic_store(&s_rf_mark_generation, next_generation(&s_windows[GUI_STREAM_SYNC_RF]));
}

void gui_stream_sync_mark_audio_start(size_t ring_tail, uint64_t bytes_written_before_tail)
{
    if (!atomic_load(&s_capture_active) || !atomic_load(&s_recording_measured)) return;
    uint64_t first = 0;
    if (!gui_stream_sync_ring_index(ring_tail, s_audio_tail_at_reset, bytes_written_before_tail,
                                    s_audio_ring_size, s_audio_frame_bytes, &first)) {
        atomic_store(&s_audio_mark_failed, true);
        return;
    }
    atomic_store(&s_audio_first, first);
    atomic_store(&s_audio_mark_generation, next_generation(&s_windows[GUI_STREAM_SYNC_AUDIO]));
}

/* --- Result ------------------------------------------------------------- */

typedef struct {
    uint32_t count;
    uint32_t hw_count;
    bool discontinuity;
    bool estimated;
    int64_t t_first_ns;
    int64_t jitter_ns;
} stream_fit_t;

static void fit_stream(anchor_window_t *w, uint32_t generation, uint64_t first,
                       uint32_t rate_hz, stream_fit_t *fit)
{
    memset(fit, 0, sizeof(*fit));
    const uint64_t published = atomic_load_explicit(&w->published, memory_order_acquire);
    if ((uint32_t)(published >> 32) != generation) return;
    fit->count = (uint32_t)published;
    if (fit->count > w->capacity) fit->count = w->capacity;
    fit->discontinuity = atomic_load(&w->discontinuity_generation) == generation;
    if (w->hw)
        for (uint32_t i = 0; i < fit->count; ++i) fit->hw_count += w->hw[i];
    fit->estimated = gui_stream_sync_estimate(w->entries, fit->count, first, rate_hz,
                                              &fit->t_first_ns, &fit->jitter_ns);
}

void gui_stream_sync_result(gui_stream_sync_result_t *out)
{
    if (!out) return;
    memset(out, 0, sizeof(*out));
    out->rf_method = "release_crossing";
    out->measured = atomic_load(&s_recording_measured);
    if (!out->measured) {
        out->reason = "not measured for this device or record mode";
        return;
    }
    out->rf_rate_hz = atomic_load(&s_rf_rate_hz);
    out->audio_rate_hz = atomic_load(&s_audio_rate_hz);

    const uint32_t rf_gen = atomic_load(&s_rf_mark_generation);
    const uint32_t audio_gen = atomic_load(&s_audio_mark_generation);
    stream_fit_t rf = {0}, audio = {0};
    if (rf_gen)
        fit_stream(&s_windows[GUI_STREAM_SYNC_RF], rf_gen, atomic_load(&s_rf_first),
                   out->rf_rate_hz, &rf);
    if (audio_gen)
        fit_stream(&s_windows[GUI_STREAM_SYNC_AUDIO], audio_gen, atomic_load(&s_audio_first),
                   out->audio_rate_hz, &audio);
    out->rf_anchors = rf.count;
    out->audio_anchors = audio.count;
    out->rf_jitter_ns = rf.jitter_ns;
    out->audio_jitter_ns = audio.jitter_ns;
    out->audio_method = !audio.count ? "none"
                      : audio.hw_count == audio.count ? "alsa_htstamp"
                      : audio.hw_count == 0 ? "clock" : "mixed";

    if (!out->rf_rate_hz || !out->audio_rate_hz) out->reason = "a stream rate is unknown";
    else if (!rf_gen) out->reason = "the RF start was not marked";
    else if (atomic_load(&s_audio_mark_failed)) out->reason = "the audio start cursor did not map to a frame";
    else if (!audio_gen) out->reason = "the audio start was not marked";
    else if (rf.discontinuity) out->reason = "RF samples were dropped during the measurement";
    else if (audio.discontinuity) out->reason = "audio frames were lost during the measurement";
    else if (rf.count < GUI_STREAM_SYNC_RF_MIN_ANCHORS) out->reason = "too few RF anchors";
    else if (audio.count < GUI_STREAM_SYNC_AUDIO_MIN_ANCHORS) out->reason = "too few audio anchors";
    else if (!rf.estimated || !audio.estimated) out->reason = "no anchor projected to the start";
    if (out->reason) return;

    out->usable = true;
    out->audio_minus_rf_ns = audio.t_first_ns - rf.t_first_ns;
    /* ns * rate stays far below 2^63 for any skew under a few hours. */
    const int64_t scaled = out->audio_minus_rf_ns * (int64_t)out->audio_rate_hz;
    out->audio_minus_rf_audio_samples = scaled >= 0 ? (scaled + NS_PER_S / 2) / NS_PER_S
                                                    : -((-scaled + NS_PER_S / 2) / NS_PER_S);
}
