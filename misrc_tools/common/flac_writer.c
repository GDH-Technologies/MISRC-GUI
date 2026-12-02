/*
 * MISRC FLAC Writer - Implementation
 *
 * Shared FLAC encoding library for CLI and GUI tools.
 */
#if defined(__linux__)
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#endif

#include "flac_writer.h"
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <ctype.h>
#include <errno.h>
#include <limits.h>
#include <sys/types.h>

#if defined(__linux__)
#include <unistd.h>
#include <sched.h>
#include <pthread.h>
typedef cpu_set_t flac_affinity_t;
#elif LIBFLAC_ENABLED == 1 && defined(_WIN32) && defined(MISRC_WINDOWS_FLAC_AFFINITY)
#define FLAC_AFFINITY_WINDOWS 1
#include <windows.h>
#include <pthread.h>
typedef GROUP_AFFINITY flac_affinity_t;
#endif
#if defined(__linux__) && !defined(__ANDROID__)
#include "threading.h"
#endif

static void flac_writer_set_affinity_error(
    char *error_message,
    size_t error_message_size,
    const char *message
) {
    if (!error_message || error_message_size == 0) return;
    snprintf(error_message, error_message_size, "%s", message ? message : "");
    error_message[error_message_size - 1] = '\0';
}

#ifdef _WIN32
const char *flac_writer_affinity_unavailable_reason(void) {
#if defined(FLAC_AFFINITY_WINDOWS)
    return GetActiveProcessorGroupCount() == 1 ? NULL : "Requires a single processor group";
#else
    return "FLAC affinity is unavailable in this build";
#endif
}
#endif

#if defined(__linux__)
static int flac_writer_cpu_count_set(const cpu_set_t *set) {
    if (!set) return 0;
    int count = 0;
    for (int cpu = 0; cpu < CPU_SETSIZE; cpu++) {
        if (CPU_ISSET(cpu, set)) count++;
    }
    return count;
}
#endif

#if defined(__linux__) || defined(FLAC_AFFINITY_WINDOWS)
static bool flac_writer_parse_affinity_cpu_list(
    const char *cpu_list,
    flac_affinity_t *target_set,
    char *error_message,
    size_t error_message_size
) {
    if (!cpu_list || !cpu_list[0]) {
        flac_writer_set_affinity_error(error_message, error_message_size, "FLAC affinity CPU list is empty");
        return false;
    }
    if (!target_set) {
        flac_writer_set_affinity_error(error_message, error_message_size, "Internal error: CPU target set is NULL");
        return false;
    }

#if defined(__linux__)
    long cpu_conf = sysconf(_SC_NPROCESSORS_CONF);
    long max_cpu_index = (cpu_conf > 0) ? (cpu_conf - 1) : (CPU_SETSIZE - 1);

    CPU_ZERO(target_set);
#else
    long max_cpu_index = (long)(sizeof(target_set->Mask) * CHAR_BIT - 1);
    *target_set = (flac_affinity_t){0};
#endif
    const char *p = cpu_list;
    bool parsed_any = false;

    while (1) {
        while (*p && isspace((unsigned char)*p)) p++;
        if (*p == '\0') break;

        if (!isdigit((unsigned char)*p)) {
            char msg[128];
            snprintf(msg, sizeof(msg), "Invalid FLAC affinity CPU list near '%c'", *p);
            flac_writer_set_affinity_error(error_message, error_message_size, msg);
            return false;
        }

        errno = 0;
        char *endptr = NULL;
        long start_cpu = strtol(p, &endptr, 10);
        if (errno != 0 || endptr == p || start_cpu < 0 || start_cpu > INT_MAX) {
            flac_writer_set_affinity_error(error_message, error_message_size, "Invalid FLAC affinity CPU index");
            return false;
        }
        p = endptr;

        while (*p && isspace((unsigned char)*p)) p++;

        long end_cpu = start_cpu;
        if (*p == '-') {
            p++;
            while (*p && isspace((unsigned char)*p)) p++;
            if (!isdigit((unsigned char)*p)) {
                flac_writer_set_affinity_error(error_message, error_message_size, "Invalid FLAC affinity range end");
                return false;
            }
            errno = 0;
            end_cpu = strtol(p, &endptr, 10);
            if (errno != 0 || endptr == p || end_cpu < 0 || end_cpu > INT_MAX) {
                flac_writer_set_affinity_error(error_message, error_message_size, "Invalid FLAC affinity range end");
                return false;
            }
            p = endptr;
            if (end_cpu < start_cpu) {
                flac_writer_set_affinity_error(error_message, error_message_size, "FLAC affinity range end is smaller than start");
                return false;
            }
        }

        if (start_cpu > max_cpu_index || end_cpu > max_cpu_index) {
            char msg[160];
            snprintf(msg, sizeof(msg),
                     "FLAC affinity CPU index out of range (max available index: %ld)",
                     max_cpu_index);
            flac_writer_set_affinity_error(error_message, error_message_size, msg);
            return false;
        }
#if defined(__linux__)
        if (end_cpu >= CPU_SETSIZE) {
            char msg[160];
            snprintf(msg, sizeof(msg),
                     "FLAC affinity CPU index exceeds CPU_SETSIZE (%d)",
                     CPU_SETSIZE - 1);
            flac_writer_set_affinity_error(error_message, error_message_size, msg);
            return false;
        }

        for (long cpu = start_cpu; cpu <= end_cpu; cpu++) {
            CPU_SET((int)cpu, target_set);
        }
#else
        for (long cpu = start_cpu; cpu <= end_cpu; cpu++) {
            target_set->Mask |= (KAFFINITY)1 << cpu;
        }
#endif
        parsed_any = true;

        while (*p && isspace((unsigned char)*p)) p++;
        if (*p == '\0') break;
        if (*p != ',') {
            char msg[128];
            snprintf(msg, sizeof(msg), "Invalid FLAC affinity separator near '%c'", *p);
            flac_writer_set_affinity_error(error_message, error_message_size, msg);
            return false;
        }
        p++; // consume comma
        while (*p && isspace((unsigned char)*p)) p++;
        if (*p == '\0') {
            flac_writer_set_affinity_error(error_message, error_message_size, "FLAC affinity list cannot end with ','");
            return false;
        }
    }

#if defined(__linux__)
    if (!parsed_any || flac_writer_cpu_count_set(target_set) == 0) {
#else
    if (!parsed_any) {
#endif
        flac_writer_set_affinity_error(error_message, error_message_size, "FLAC affinity list produced no CPU targets");
        return false;
    }

#if defined(__linux__)
    cpu_set_t allowed_set;
    if (sched_getaffinity(0, sizeof(allowed_set), &allowed_set) == 0) {
        for (int cpu = 0; cpu < CPU_SETSIZE; cpu++) {
            if (CPU_ISSET(cpu, target_set) && !CPU_ISSET(cpu, &allowed_set)) {
                char msg[192];
                snprintf(msg, sizeof(msg),
                         "FLAC affinity CPU %d is not available in current process affinity mask",
                         cpu);
                flac_writer_set_affinity_error(error_message, error_message_size, msg);
                return false;
            }
        }
    }
#else
    GROUP_AFFINITY current_group;
    DWORD_PTR process_mask, system_mask;
    const char *unavailable = flac_writer_affinity_unavailable_reason();
    if (unavailable) {
        flac_writer_set_affinity_error(error_message, error_message_size, unavailable);
        return false;
    }
    if (!GetThreadGroupAffinity(GetCurrentThread(), &current_group) ||
        !GetProcessAffinityMask(GetCurrentProcess(), &process_mask, &system_mask)) {
        char msg[160];
        snprintf(msg, sizeof(msg), "Cannot query Windows FLAC CPU affinity (error %lu)", GetLastError());
        flac_writer_set_affinity_error(error_message, error_message_size, msg);
        return false;
    }
    if (target_set->Mask & ~(process_mask & system_mask)) {
        char msg[192];
        snprintf(msg, sizeof(msg), "FLAC affinity CPU list includes CPUs unavailable in processor group %u (allowed mask 0x%llx)",
                 (unsigned)current_group.Group, (unsigned long long)(process_mask & system_mask));
        flac_writer_set_affinity_error(error_message, error_message_size, msg);
        return false;
    }
    target_set->Group = current_group.Group;
#endif

    return true;
}
#endif

bool flac_writer_affinity_supported(void) {
#if defined(_WIN32)
    return flac_writer_affinity_unavailable_reason() == NULL;
#elif defined(__linux__)
    return true;
#else
    return false;
#endif
}

bool flac_writer_validate_affinity_cpu_list(
    const char *cpu_list,
    char *error_message,
    size_t error_message_size
) {
#if defined(__linux__) || defined(FLAC_AFFINITY_WINDOWS)
    flac_affinity_t parsed_set;
    return flac_writer_parse_affinity_cpu_list(
        cpu_list,
        &parsed_set,
        error_message,
        error_message_size
    );
#else
    (void)cpu_list;
    flac_writer_set_affinity_error(
        error_message,
        error_message_size,
#if defined(_WIN32)
        "FLAC affinity is unavailable in this Windows build"
#else
        "FLAC affinity is available on Linux and compatible Windows builds"
#endif
    );
    return false;
#endif
}

#if LIBFLAC_ENABLED == 1

#include "FLAC/stream_encoder.h"
#include "FLAC/metadata.h"

#if defined(_WIN32) || defined(_WIN64)
typedef __int64 flac_file_off_t;
#define FLAC_STREAM_FSEEK _fseeki64
#define FLAC_STREAM_FTELL _ftelli64
#else
typedef off_t flac_file_off_t;
#define FLAC_STREAM_FSEEK fseeko
#define FLAC_STREAM_FTELL ftello
#endif

static FLAC__uint64 flac_stream_max_offset(void) {
#if defined(_WIN32) || defined(_WIN64)
    return (FLAC__uint64)INT64_MAX;
#else
    if (sizeof(flac_file_off_t) >= sizeof(int64_t)) {
        return (FLAC__uint64)INT64_MAX;
    }
    if (sizeof(flac_file_off_t) >= sizeof(long)) {
        return (FLAC__uint64)LONG_MAX;
    }
    return (FLAC__uint64)INT_MAX;
#endif
}

/* ============================================================================
 * Internal Writer Structure
 * ============================================================================ */
struct flac_writer {
    FLAC__StreamEncoder *encoder;
    FLAC__StreamMetadata *seektable;
    FLAC__StreamMetadata *vorbis_comment;  // User VC so encoder doesn't auto-append one after padding
    FLAC__StreamMetadata *padding;         // Padding after VC for in-place post-encode metadata updates
    FILE *output_file;
    bool use_stream_callbacks;       // Stream mode vs FILE mode

    // Configuration (copy)
    flac_writer_config_t config;
#if defined(FLAC_AFFINITY_WINDOWS)
    // Published by the writer before its first process call can create workers.
    flac_affinity_t affinity;
    DWORD worker_affinity_error;
    bool worker_affinity_error_reported;
#endif

    // Statistics
    uint64_t samples_written;
    uint64_t samples_committed;      // samples in frames that reached the file
    uint64_t bytes_written;
    int last_write_errno;            // errno of the last failed output write
    size_t initial_tags_dropped;     // config.initial_tags libFLAC refused

    // Error state
    flac_writer_error_t last_error;
    char error_message[256];

    // Conversion buffer for int16->int32
    int32_t *conv_buffer;
    size_t conv_buffer_size;
};

/* ============================================================================
 * Thread count status strings (for FLAC API v14+)
 * ============================================================================ */
#if defined(HAVE_FLAC_THREADING) && HAVE_FLAC_THREADING && \
    defined(FLAC_API_VERSION_CURRENT) && FLAC_API_VERSION_CURRENT >= 14
static const char* flac_thread_status_string(uint32_t status) {
    switch (status) {
        case FLAC__STREAM_ENCODER_SET_NUM_THREADS_OK:
            return "OK";
        case FLAC__STREAM_ENCODER_SET_NUM_THREADS_NOT_COMPILED_WITH_MULTITHREADING_ENABLED:
            return "Not compiled with multithreading";
        case FLAC__STREAM_ENCODER_SET_NUM_THREADS_ALREADY_INITIALIZED:
            return "Already initialized";
        case FLAC__STREAM_ENCODER_SET_NUM_THREADS_TOO_MANY_THREADS:
            return "Too many threads";
        default:
            return "Unknown error";
    }
}
#endif

/* ============================================================================
 * Stream Callbacks (for stream mode)
 * These callbacks enable libflac to update metadata (STREAMINFO, seektable)
 * after encoding is complete, which is required for proper file loading.
 * ============================================================================ */

// Write callback - writes encoded data to file and tracks bytes
static FLAC__StreamEncoderWriteStatus stream_write_callback(
    const FLAC__StreamEncoder *encoder,
    const FLAC__byte buffer[],
    size_t bytes,
    uint32_t samples,
    uint32_t current_frame,
    void *client_data)
{
    (void)encoder; (void)current_frame;
    flac_writer_t *writer = (flac_writer_t *)client_data;

    errno = 0;
    size_t written = writer->config.sink_write ?
        writer->config.sink_write(buffer, 1, bytes, writer->output_file) :
        fwrite(buffer, 1, bytes, writer->output_file);
    if (written != bytes) {
        /* Fatal for libFLAC: the encoder never leaves CLIENT_ERROR. */
        writer->last_write_errno = errno ? errno : EIO;
        return FLAC__STREAM_ENCODER_WRITE_STATUS_FATAL_ERROR;
    }

    writer->bytes_written += bytes;
    writer->samples_committed += samples;  /* 0 for metadata writes */

    // Call user callback if provided
    if (writer->config.bytes_cb) {
        writer->config.bytes_cb(writer->config.callback_user_data, bytes);
    }

    return FLAC__STREAM_ENCODER_WRITE_STATUS_OK;
}

// Seek callback - allows libflac to seek back and update metadata
static FLAC__StreamEncoderSeekStatus stream_seek_callback(
    const FLAC__StreamEncoder *encoder,
    FLAC__uint64 absolute_byte_offset,
    void *client_data)
{
    (void)encoder;
    flac_writer_t *writer = (flac_writer_t *)client_data;
    if (absolute_byte_offset > flac_stream_max_offset()) {
        return FLAC__STREAM_ENCODER_SEEK_STATUS_ERROR;
    }
    if ((writer->config.sink_seek ?
         writer->config.sink_seek(writer->output_file, (int64_t)absolute_byte_offset, SEEK_SET) :
         FLAC_STREAM_FSEEK(writer->output_file, (flac_file_off_t)absolute_byte_offset, SEEK_SET)) != 0) {
        return FLAC__STREAM_ENCODER_SEEK_STATUS_ERROR;
    }
    return FLAC__STREAM_ENCODER_SEEK_STATUS_OK;
}

// Tell callback - reports current file position to libflac
static FLAC__StreamEncoderTellStatus stream_tell_callback(
    const FLAC__StreamEncoder *encoder,
    FLAC__uint64 *absolute_byte_offset,
    void *client_data)
{
    (void)encoder;
    flac_writer_t *writer = (flac_writer_t *)client_data;
    flac_file_off_t pos = writer->config.sink_tell ?
        (flac_file_off_t)writer->config.sink_tell(writer->output_file) :
        FLAC_STREAM_FTELL(writer->output_file);
    if (pos < 0) {
        return FLAC__STREAM_ENCODER_TELL_STATUS_ERROR;
    }
    *absolute_byte_offset = (FLAC__uint64)pos;
    return FLAC__STREAM_ENCODER_TELL_STATUS_OK;
}

/* ============================================================================
 * Error Reporting Helper
 * ============================================================================ */
static void report_error(flac_writer_t *writer, flac_writer_error_t error, const char *msg) {
    writer->last_error = error;
    strncpy(writer->error_message, msg, sizeof(writer->error_message) - 1);
    writer->error_message[sizeof(writer->error_message) - 1] = '\0';

    if (writer->config.error_cb) {
        writer->config.error_cb(writer->config.callback_user_data, error, msg);
    }
}

#if defined(FLAC_AFFINITY_WINDOWS)
typedef struct {
    SRWLOCK lock;
    CONDITION_VARIABLE ready;
    const GROUP_AFFINITY *affinity;
    void *(*entry)(void *);
    void *arg;
    DWORD affinity_error;
    bool started;
} flac_worker_start_t;

static _Thread_local flac_writer_t *flac_starting_workers;

static void *flac_worker_start(void *arg) {
    flac_worker_start_t *start = arg;
    AcquireSRWLockExclusive(&start->lock);
    void *(*entry)(void *) = start->entry;
    void *entry_arg = start->arg;
    if (!SetThreadGroupAffinity(GetCurrentThread(), start->affinity, NULL)) {
        start->affinity_error = GetLastError();
    }
    start->started = true;
    WakeConditionVariable(&start->ready);
    ReleaseSRWLockExclusive(&start->lock);

    // libFLAC waits for this worker even when setting affinity fails.
    return entry(entry_arg);
}

int __real_pthread_create(pthread_t *thread, const pthread_attr_t *attr,
                          void *(*entry)(void *), void *arg);

// The Windows GUI link redirects static libFLAC's worker creation here.
int __wrap_pthread_create(pthread_t *thread, const pthread_attr_t *attr,
                          void *(*entry)(void *), void *arg) {
    flac_writer_t *writer = flac_starting_workers;
    if (!writer || arg != writer->encoder) {
        return __real_pthread_create(thread, attr, entry, arg);
    }

    // Wait for the worker to take the entry arguments and apply affinity.
    // This keeps the handoff on the stack without an extra allocation failure.
    flac_worker_start_t start = {
        .lock = SRWLOCK_INIT,
        .ready = CONDITION_VARIABLE_INIT,
        .affinity = &writer->affinity,
        .entry = entry,
        .arg = arg,
    };
    int rc = __real_pthread_create(thread, attr, flac_worker_start, &start);
    if (rc != 0) return rc;

    AcquireSRWLockExclusive(&start.lock);
    while (!start.started) {
        SleepConditionVariableSRW(&start.ready, &start.lock, INFINITE, 0);
    }
    if (!writer->worker_affinity_error) {
        writer->worker_affinity_error = start.affinity_error;
    }
    ReleaseSRWLockExclusive(&start.lock);
    return 0;
}

static void flac_writer_report_worker_affinity_error(flac_writer_t *writer) {
    if (writer->worker_affinity_error_reported) return;
    DWORD error = writer->worker_affinity_error;
    if (error) {
        char msg[256];
        snprintf(msg, sizeof(msg), "Failed to apply FLAC compression worker affinity \"%s\" (Windows error %lu)",
                 writer->config.affinity_cpu_list, error);
        writer->worker_affinity_error_reported = true;
        report_error(writer, FLAC_WRITER_ERR_AFFINITY, msg);
    }
}
#endif

/* ============================================================================
 * Default Configuration
 * ============================================================================ */
flac_writer_config_t flac_writer_default_config(void) {
    flac_writer_config_t config = {
        .sample_rate = 40000,
        .bits_per_sample = 16,
        .compression_level = 1,
        .verify = false,
        .num_threads = 0,  // Auto-detect
        .affinity_enabled = false,
        .affinity_cpu_list = "",
        .enable_seektable = true,
        .seektable_spacing = 1 << 18,  // ~6.5 seconds at 40kHz
        .padding_bytes = 4096,
        .initial_tags = NULL,
        .initial_tag_count = 0,
        .error_cb = NULL,
        .bytes_cb = NULL,
        .callback_user_data = NULL
    };
    return config;
}

/* ============================================================================
 * Internal: Configure Encoder (common setup for both modes)
 * ============================================================================ */
static flac_writer_error_t configure_encoder(flac_writer_t *writer) {
    FLAC__StreamEncoder *enc = writer->encoder;
    FLAC__bool ok = true;

    ok &= FLAC__stream_encoder_set_verify(enc, writer->config.verify);
    ok &= FLAC__stream_encoder_set_compression_level(enc, writer->config.compression_level);
    ok &= FLAC__stream_encoder_set_channels(enc, 1);  // Always mono for MISRC
    ok &= FLAC__stream_encoder_set_bits_per_sample(enc, writer->config.bits_per_sample);
    ok &= FLAC__stream_encoder_set_sample_rate(enc, writer->config.sample_rate);
    ok &= FLAC__stream_encoder_set_total_samples_estimate(enc, 0);  // Unknown length

    if (!ok) {
        report_error(writer, FLAC_WRITER_ERR_CONFIG, "Failed to configure FLAC encoder parameters");
        return FLAC_WRITER_ERR_CONFIG;
    }

    // Multi-threading (FLAC API v14+) - changed from previous version to allow explicit single-threaded mode with num_threads=1
#if defined(HAVE_FLAC_THREADING) && HAVE_FLAC_THREADING
    if (writer->config.num_threads != 1) {  // 1 means explicitly single-threaded
        uint32_t threads = writer->config.num_threads;
        uint32_t status = FLAC__stream_encoder_set_num_threads(enc, threads);
        if (status != FLAC__STREAM_ENCODER_SET_NUM_THREADS_OK) {
            char msg[256];
            snprintf(msg, sizeof(msg), "Failed to set FLAC threads: %s",
                     flac_thread_status_string(status));
            report_error(writer, FLAC_WRITER_ERR_THREADS, msg);
            // Non-fatal - continue with default threading
        }
    }
#endif

    /* Metadata block order in the output file (STREAMINFO is always first,
     * auto-created by the encoder):
     *   STREAMINFO -> SEEKTABLE -> VORBIS_COMMENT -> PADDING -> audio
     *
     * Providing our own VORBIS_COMMENT pins where it lands (libFLAC otherwise
     * inserts one right after STREAMINFO). The PADDING block is both the last
     * block and the one right after the VORBIS_COMMENT, because the two
     * libFLAC metadata APIs absorb growth differently: the chain API
     * (flac_writer_embed_tags) can only trim a trailing PADDING block, and the
     * simple-iterator API (upstream's recorder finalize) can only grow a block
     * into the PADDING that immediately follows it. This layout serves both,
     * so the post-encode duration tags are an in-place write — no temp file,
     * no full-file rewrite. Without the padding either API must rewrite the
     * entire multi-GB FLAC file to a temp copy for any metadata change.
     * config.padding_bytes == 0 keeps the legacy layout (seektable only).
     * On any failure below the caller frees whatever blocks are non-NULL. */
    FLAC__StreamMetadata *meta[3];
    uint32_t n_meta = 0;

    if (writer->config.enable_seektable) {
        writer->seektable = FLAC__metadata_object_new(FLAC__METADATA_TYPE_SEEKTABLE);
        if (!writer->seektable) {
            report_error(writer, FLAC_WRITER_ERR_SEEKTABLE, "Failed to allocate seektable");
            return FLAC_WRITER_ERR_SEEKTABLE;
        }

        uint32_t spacing = writer->config.seektable_spacing;
        if (spacing == 0) spacing = 1 << 18;

        // Estimate for very long recordings (up to ~1.5 years at 40kHz)
        if (!FLAC__metadata_object_seektable_template_append_spaced_points(
                writer->seektable, spacing, (uint64_t)1 << 41)) {
            report_error(writer, FLAC_WRITER_ERR_SEEKTABLE, "Failed to configure seektable");
            return FLAC_WRITER_ERR_SEEKTABLE;
        }
        meta[n_meta++] = writer->seektable;
    }

    if (writer->config.padding_bytes > 0) {
        writer->vorbis_comment = FLAC__metadata_object_new(FLAC__METADATA_TYPE_VORBIS_COMMENT);
        if (!writer->vorbis_comment) {
            report_error(writer, FLAC_WRITER_ERR_CONFIG, "Failed to allocate FLAC vorbis comment");
            return FLAC_WRITER_ERR_CONFIG;
        }
        /* The encoder sets the vendor string during init; we leave it empty here. */

        /* Caller tags go in now, at init, so they are on disk before the
         * first audio frame and survive a capture that never reaches
         * finalize. A refused tag is skipped, never fatal: losing a label
         * must not lose a capture. */
        for (size_t i = 0; i < writer->config.initial_tag_count; i++) {
            const flac_writer_tag_t *t = &writer->config.initial_tags[i];
            FLAC__StreamMetadata_VorbisComment_Entry entry;
            if (!t->key || !t->value ||
                !FLAC__metadata_object_vorbiscomment_entry_from_name_value_pair(
                    &entry, t->key, t->value)) {
                writer->initial_tags_dropped++;
                continue;
            }
            /* copy=false transfers entry ownership to the block on success */
            if (!FLAC__metadata_object_vorbiscomment_append_comment(
                    writer->vorbis_comment, entry, false)) {
                free(entry.entry);
                writer->initial_tags_dropped++;
            }
        }

        writer->padding = FLAC__metadata_object_new(FLAC__METADATA_TYPE_PADDING);
        if (!writer->padding) {
            report_error(writer, FLAC_WRITER_ERR_CONFIG, "Failed to allocate padding block");
            return FLAC_WRITER_ERR_CONFIG;
        }
        writer->padding->length = writer->config.padding_bytes;
        meta[n_meta++] = writer->vorbis_comment;
        meta[n_meta++] = writer->padding;
    }

    if (!writer->vorbis_comment) {
        /* Legacy layout (no padding, so no VORBIS_COMMENT block). */
        writer->initial_tags_dropped += writer->config.initial_tag_count;
    }
    /* The caller's array need only live through create. */
    writer->config.initial_tags = NULL;
    writer->config.initial_tag_count = 0;

    if (n_meta > 0 && !FLAC__stream_encoder_set_metadata(enc, meta, n_meta)) {
        report_error(writer, FLAC_WRITER_ERR_CONFIG, "Failed to set encoder metadata");
        return FLAC_WRITER_ERR_CONFIG;
    }

    return FLAC_WRITER_OK;
}

flac_writer_error_t flac_writer_apply_thread_affinity(flac_writer_t *writer) {
    if (!writer) return FLAC_WRITER_ERR_ALLOC;

    if (!writer->config.affinity_enabled) {
        return FLAC_WRITER_OK;
    }

#if (defined(__linux__) && !defined(__ANDROID__)) || defined(FLAC_AFFINITY_WINDOWS)
    flac_affinity_t target_set;
    char parse_err[256];
    if (!flac_writer_parse_affinity_cpu_list(
            writer->config.affinity_cpu_list,
            &target_set,
            parse_err,
            sizeof(parse_err))) {
        report_error(writer, FLAC_WRITER_ERR_AFFINITY, parse_err);
        return FLAC_WRITER_ERR_AFFINITY;
    }

#if defined(__linux__) && !defined(__ANDROID__)
    int rc = pthread_setaffinity_np(pthread_self(), sizeof(target_set), &target_set);
    if (rc != 0) {
        char msg[256];
        snprintf(msg, sizeof(msg), "Failed to apply FLAC thread affinity \"%s\": %s",
                 writer->config.affinity_cpu_list[0] ? writer->config.affinity_cpu_list : "(empty)",
                 strerror(rc));
        report_error(writer, FLAC_WRITER_ERR_AFFINITY, msg);
        return FLAC_WRITER_ERR_AFFINITY;
    }
#else
    if (!SetThreadGroupAffinity(GetCurrentThread(), &target_set, NULL)) {
        char msg[256];
        snprintf(msg, sizeof(msg), "Failed to apply FLAC writer affinity \"%s\" (Windows error %lu)",
                 writer->config.affinity_cpu_list, GetLastError());
        report_error(writer, FLAC_WRITER_ERR_AFFINITY, msg);
        return FLAC_WRITER_ERR_AFFINITY;
    }
    writer->affinity = target_set;
#endif

    return FLAC_WRITER_OK;
#elif defined(_WIN32)
    report_error(writer, FLAC_WRITER_ERR_AFFINITY, "FLAC affinity is unavailable in this Windows build");
    return FLAC_WRITER_ERR_AFFINITY;
#else
    report_error(writer, FLAC_WRITER_ERR_AFFINITY, "FLAC affinity is available on Linux and compatible Windows builds");
    return FLAC_WRITER_ERR_AFFINITY;
#endif
}

/* ============================================================================
 * Create Writer (FILE mode)
 * ============================================================================ */
flac_writer_t *flac_writer_create_file(FILE *output_file, const flac_writer_config_t *config) {
    flac_writer_t *writer = calloc(1, sizeof(flac_writer_t));
    if (!writer) return NULL;

    writer->config = *config;
    writer->output_file = output_file;
    writer->use_stream_callbacks = false;

    writer->encoder = FLAC__stream_encoder_new();
    if (!writer->encoder) {
        report_error(writer, FLAC_WRITER_ERR_ALLOC, "Failed to allocate FLAC encoder");
        free(writer);
        return NULL;
    }

    flac_writer_error_t err = configure_encoder(writer);
    if (err != FLAC_WRITER_OK) {
        FLAC__stream_encoder_delete(writer->encoder);
        if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
        if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
        if (writer->padding) FLAC__metadata_object_delete(writer->padding);
        free(writer);
        return NULL;
    }

    FLAC__StreamEncoderInitStatus init_status =
        FLAC__stream_encoder_init_FILE(writer->encoder, output_file, NULL, NULL);

    if (init_status != FLAC__STREAM_ENCODER_INIT_STATUS_OK) {
        char msg[256];
        snprintf(msg, sizeof(msg), "FLAC init failed: %s",
                 FLAC__StreamEncoderInitStatusString[init_status]);
        report_error(writer, FLAC_WRITER_ERR_INIT, msg);
        FLAC__stream_encoder_delete(writer->encoder);
        if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
        if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
        if (writer->padding) FLAC__metadata_object_delete(writer->padding);
        free(writer);
        return NULL;
    }

    return writer;
}

/* ============================================================================
 * Create Writer (Stream callback mode)
 * ============================================================================ */
flac_writer_t *flac_writer_create_stream(FILE *output_file, const flac_writer_config_t *config) {
    flac_writer_t *writer = calloc(1, sizeof(flac_writer_t));
    if (!writer) return NULL;

    writer->config = *config;
    writer->output_file = output_file;
    writer->use_stream_callbacks = true;

    writer->encoder = FLAC__stream_encoder_new();
    if (!writer->encoder) {
        report_error(writer, FLAC_WRITER_ERR_ALLOC, "Failed to allocate FLAC encoder");
        free(writer);
        return NULL;
    }

    flac_writer_error_t err = configure_encoder(writer);
    if (err != FLAC_WRITER_OK) {
        FLAC__stream_encoder_delete(writer->encoder);
        if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
        if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
        if (writer->padding) FLAC__metadata_object_delete(writer->padding);
        free(writer);
        return NULL;
    }

    // Use stream mode with seek/tell callbacks so libflac can update
    // STREAMINFO and seektable metadata after encoding completes.
    // This is critical for proper file loading in players like Audacity.
    FLAC__StreamEncoderInitStatus init_status =
        FLAC__stream_encoder_init_stream(
            writer->encoder,
            stream_write_callback,
            stream_seek_callback,   // enables metadata updates
            stream_tell_callback,   // enables metadata updates
            NULL,                   // metadata callback (not needed with seek/tell)
            writer
        );

    if (init_status != FLAC__STREAM_ENCODER_INIT_STATUS_OK) {
        char msg[256];
        snprintf(msg, sizeof(msg), "FLAC stream init failed: %s",
                 FLAC__StreamEncoderInitStatusString[init_status]);
        report_error(writer, FLAC_WRITER_ERR_INIT, msg);
        FLAC__stream_encoder_delete(writer->encoder);
        if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
        if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
        if (writer->padding) FLAC__metadata_object_delete(writer->padding);
        free(writer);
        return NULL;
    }

    return writer;
}

/* libFLAC starts its encoder workers inside FLAC__stream_encoder_process() --
 * a few at a time, on the calling thread -- and each copies the caller's
 * scheduling. The GUI and the CLI call in from a SCHED_FIFO writer, and nothing
 * throttles a realtime encode that falls behind, so these calls run in the
 * normal class (SCHED_OTHER at the strongest nice allowed) and the writer gets
 * its own class back on return. A single-threaded encoder has no workers and
 * keeps the writer's class. */
typedef struct {
#if defined(__linux__) && !defined(__ANDROID__)
    thrd_sched_saved_t saved;
#endif
    bool active;
} flac_worker_sched_t;

static void flac_worker_sched_enter(const flac_writer_t *writer, flac_worker_sched_t *sched) {
    sched->active = writer->config.num_threads != 1;
#if defined(__linux__) && !defined(__ANDROID__)
    if (sched->active) thrd_sched_enter_normal(&sched->saved);
#endif
}

static void flac_worker_sched_leave(const flac_worker_sched_t *sched) {
#if defined(__linux__) && !defined(__ANDROID__)
    if (sched->active) thrd_sched_restore(&sched->saved);
#else
    (void)sched;
#endif
}

/* ============================================================================
 * Process Samples (int32_t)
 * ============================================================================ */
int flac_writer_process(flac_writer_t *writer, const int32_t *samples, uint32_t num_samples) {
    if (!writer || !samples || num_samples == 0) return -1;

    // FLAC expects pointer to array of pointers (for multi-channel)
    // For mono, we pass address of our single pointer
    const FLAC__int32 *channel_ptrs[1] = { samples };

    flac_worker_sched_t sched;
    flac_worker_sched_enter(writer, &sched);
#if defined(FLAC_AFFINITY_WINDOWS)
    flac_writer_t *previous_writer = flac_starting_workers;
    flac_starting_workers = writer->affinity.Mask ? writer : NULL;
#endif
    FLAC__bool ok = FLAC__stream_encoder_process(writer->encoder, channel_ptrs, num_samples);
#if defined(FLAC_AFFINITY_WINDOWS)
    flac_starting_workers = previous_writer;
    if (writer->affinity.Mask) flac_writer_report_worker_affinity_error(writer);
#endif
    flac_worker_sched_leave(&sched);
    if (!ok) {
        char msg[256];
        snprintf(msg, sizeof(msg), "FLAC process error: %s",
                 FLAC__StreamEncoderStateString[FLAC__stream_encoder_get_state(writer->encoder)]);
        report_error(writer, FLAC_WRITER_ERR_PROCESS, msg);
        return -1;
    }

    writer->samples_written += num_samples;
    return (int)num_samples;
}

/* ============================================================================
 * Process Samples (int16_t convenience)
 * ============================================================================ */
int flac_writer_process_int16(flac_writer_t *writer, const int16_t *samples, uint32_t num_samples) {
    if (!writer || !samples || num_samples == 0) return -1;

    // Ensure conversion buffer is large enough
    if (writer->conv_buffer_size < num_samples) {
        int32_t *new_buf = realloc(writer->conv_buffer, num_samples * sizeof(int32_t));
        if (!new_buf) {
            report_error(writer, FLAC_WRITER_ERR_ALLOC, "Failed to allocate conversion buffer");
            return -1;
        }
        writer->conv_buffer = new_buf;
        writer->conv_buffer_size = num_samples;
    }

    // Convert int16 to int32 (sign-extend)
    for (uint32_t i = 0; i < num_samples; i++) {
        writer->conv_buffer[i] = samples[i];
    }

    return flac_writer_process(writer, writer->conv_buffer, num_samples);
}

/* ============================================================================
 * Finish Encoding
 * ============================================================================ */
flac_writer_error_t flac_writer_finish(flac_writer_t *writer) {
    if (!writer) return FLAC_WRITER_ERR_ALLOC;

    // Sort seektable before finishing
    if (writer->seektable) {
        FLAC__metadata_object_seektable_template_sort(writer->seektable, false);

        // Fix seektable for libflac < 1.5 (set unused points to placeholder)
#if !defined(FLAC_API_VERSION_CURRENT) || FLAC_API_VERSION_CURRENT < 14
        for (int i = (int)writer->seektable->data.seek_table.num_points - 1; i >= 0; i--) {
            if (writer->seektable->data.seek_table.points[i].stream_offset != 0) break;
            writer->seektable->data.seek_table.points[i].sample_number = 0xFFFFFFFFFFFFFFFFULL;
        }
#endif
    }

    flac_worker_sched_t sched;
    flac_worker_sched_enter(writer, &sched);
    FLAC__bool ok = FLAC__stream_encoder_finish(writer->encoder);
    flac_worker_sched_leave(&sched);
    flac_writer_error_t result = FLAC_WRITER_OK;

    if (!ok) {
        char msg[256];
        snprintf(msg, sizeof(msg), "FLAC finish error: %s",
                 FLAC__StreamEncoderStateString[FLAC__stream_encoder_get_state(writer->encoder)]);
        report_error(writer, FLAC_WRITER_ERR_FINISH, msg);
        result = FLAC_WRITER_ERR_FINISH;
    }

    // Cleanup
    if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
    if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
    if (writer->padding) FLAC__metadata_object_delete(writer->padding);
    FLAC__stream_encoder_delete(writer->encoder);
    if (writer->conv_buffer) free(writer->conv_buffer);
    free(writer);

    return result;
}

/* ============================================================================
 * Post-close STREAMINFO fixup
 * ============================================================================ */
bool flac_writer_finalize_streaminfo(const char *path, uint64_t samples_written) {
    if (!path || !path[0]) return false;

    // STREAMINFO.total_samples is 36 bits wide. Below the limit libFLAC's
    // encoder finish already wrote the exact count; no rewrite needed.
    const uint64_t max_total_samples = ((uint64_t)1 << 36) - 1;
    if (samples_written <= max_total_samples) return true;

    FLAC__Metadata_Chain *chain = FLAC__metadata_chain_new();
    if (!chain) return false;

    bool success = false;
    if (FLAC__metadata_chain_read(chain, path)) {
        FLAC__Metadata_Iterator *iter = FLAC__metadata_iterator_new();
        if (iter) {
            FLAC__metadata_iterator_init(iter, chain);
            FLAC__StreamMetadata *block = FLAC__metadata_iterator_get_block(iter);
            if (block && block->type == FLAC__METADATA_TYPE_STREAMINFO) {
                block->data.stream_info.total_samples = 0; // 0 = unknown per FLAC spec
                success = FLAC__metadata_chain_write(chain, /*use_padding=*/true,
                                                     /*preserve_file_stats=*/true);
            }
            FLAC__metadata_iterator_delete(iter);
        }
    }
    FLAC__metadata_chain_delete(chain);
    return success;
}

/* ============================================================================
 * Post-close vorbis tag embedding (in-place via reserved padding)
 * ============================================================================ */
bool flac_writer_embed_tags(const char *path, const flac_writer_tag_t *tags,
                            size_t n_tags, bool *rewrote) {
    if (rewrote) *rewrote = false;
    if (!path || !path[0] || !tags || n_tags == 0) return false;

    FLAC__Metadata_Chain *chain = FLAC__metadata_chain_new();
    if (!chain) return false;

    bool success = false;
    if (FLAC__metadata_chain_read(chain, path)) {
        FLAC__Metadata_Iterator *iter = FLAC__metadata_iterator_new();
        if (iter) {
            FLAC__metadata_iterator_init(iter, chain);
            FLAC__StreamMetadata *vc = NULL;
            do {
                FLAC__StreamMetadata *b = FLAC__metadata_iterator_get_block(iter);
                if (b && b->type == FLAC__METADATA_TYPE_VORBIS_COMMENT) {
                    vc = b;
                    break;
                }
            } while (FLAC__metadata_iterator_next(iter));

            bool created_vc = false;
            if (!vc) {
                vc = FLAC__metadata_object_new(FLAC__METADATA_TYPE_VORBIS_COMMENT);
                created_vc = (vc != NULL);
            }

            bool ok = (vc != NULL);
            for (size_t i = 0; ok && i < n_tags; i++) {
                FLAC__StreamMetadata_VorbisComment_Entry entry;
                if (!FLAC__metadata_object_vorbiscomment_entry_from_name_value_pair(
                        &entry, tags[i].key, tags[i].value)) {
                    ok = false;
                    break;
                }
                /* copy=false transfers entry ownership to the block on success */
                if (!FLAC__metadata_object_vorbiscomment_append_comment(vc, entry, false)) {
                    free(entry.entry);
                    ok = false;
                }
            }

            if (ok && created_vc) {
                /* Insert the new block directly after STREAMINFO. */
                FLAC__metadata_iterator_init(iter, chain);
                ok = FLAC__metadata_iterator_insert_block_after(iter, vc);
            }
            if (!ok && created_vc && vc) {
                FLAC__metadata_object_delete(vc);
            }

            if (ok) {
                if (rewrote) {
                    *rewrote = FLAC__metadata_chain_check_if_tempfile_needed(
                        chain, /*use_padding=*/true);
                }
                success = FLAC__metadata_chain_write(chain, /*use_padding=*/true,
                                                     /*preserve_file_stats=*/true);
            }
            FLAC__metadata_iterator_delete(iter);
        }
    }
    FLAC__metadata_chain_delete(chain);
    return success;
}

/* ============================================================================
 * Abort (cleanup without finalizing)
 * ============================================================================ */
void flac_writer_abort(flac_writer_t *writer) {
    if (!writer) return;

    if (writer->seektable) FLAC__metadata_object_delete(writer->seektable);
    if (writer->vorbis_comment) FLAC__metadata_object_delete(writer->vorbis_comment);
    if (writer->padding) FLAC__metadata_object_delete(writer->padding);
    FLAC__stream_encoder_delete(writer->encoder);
    if (writer->conv_buffer) free(writer->conv_buffer);
    free(writer);
}

/* ============================================================================
 * Utility Functions
 * ============================================================================ */
const char *flac_writer_get_error_string(flac_writer_t *writer) {
    return writer ? writer->error_message : "NULL writer";
}

uint64_t flac_writer_get_samples_written(flac_writer_t *writer) {
    return writer ? writer->samples_written : 0;
}

uint64_t flac_writer_get_samples_committed(flac_writer_t *writer) {
    return writer ? writer->samples_committed : 0;
}

int flac_writer_get_last_write_errno(flac_writer_t *writer) {
    return writer ? writer->last_write_errno : 0;
}

uint64_t flac_writer_get_bytes_written(flac_writer_t *writer) {
    return writer ? writer->bytes_written : 0;
}

size_t flac_writer_initial_tags_dropped(const flac_writer_t *writer) {
    return writer ? writer->initial_tags_dropped : 0;
}

bool flac_writer_available(void) {
    return true;
}

const char *flac_writer_get_flac_version(void) {
    return FLAC__VERSION_STRING;
}

bool flac_writer_multithreading_available(void) {
#if defined(FLAC_API_VERSION_CURRENT) && FLAC_API_VERSION_CURRENT >= 14
    return true;
#else
    return false;
#endif
}

#else // LIBFLAC_ENABLED != 1

/* ============================================================================
 * Stub implementations when FLAC is disabled
 * ============================================================================ */

flac_writer_config_t flac_writer_default_config(void) {
    flac_writer_config_t config = {0};
    return config;
}

flac_writer_t *flac_writer_create_file(FILE *f, const flac_writer_config_t *c) {
    (void)f; (void)c;
    return NULL;
}

flac_writer_t *flac_writer_create_stream(FILE *f, const flac_writer_config_t *c) {
    (void)f; (void)c;
    return NULL;
}

int flac_writer_process(flac_writer_t *w, const int32_t *s, uint32_t n) {
    (void)w; (void)s; (void)n;
    return -1;
}

int flac_writer_process_int16(flac_writer_t *w, const int16_t *s, uint32_t n) {
    (void)w; (void)s; (void)n;
    return -1;
}

flac_writer_error_t flac_writer_finish(flac_writer_t *w) {
    (void)w;
    return FLAC_WRITER_ERR_DISABLED;
}

bool flac_writer_finalize_streaminfo(const char *path, uint64_t samples_written) {
    (void)path; (void)samples_written;
    return false;
}

bool flac_writer_embed_tags(const char *path, const flac_writer_tag_t *tags,
                            size_t n_tags, bool *rewrote) {
    (void)path; (void)tags; (void)n_tags;
    if (rewrote) *rewrote = false;
    return false;
}

void flac_writer_abort(flac_writer_t *w) { (void)w; }

const char *flac_writer_get_error_string(flac_writer_t *w) {
    (void)w;
    return "FLAC support not compiled in";
}

uint64_t flac_writer_get_samples_written(flac_writer_t *w) { (void)w; return 0; }
uint64_t flac_writer_get_samples_committed(flac_writer_t *w) { (void)w; return 0; }
int flac_writer_get_last_write_errno(flac_writer_t *w) { (void)w; return 0; }
uint64_t flac_writer_get_bytes_written(flac_writer_t *w) { (void)w; return 0; }
size_t flac_writer_initial_tags_dropped(const flac_writer_t *w) { (void)w; return 0; }
bool flac_writer_available(void) { return false; }
const char *flac_writer_get_flac_version(void) { return "N/A"; }
bool flac_writer_multithreading_available(void) { return false; }
flac_writer_error_t flac_writer_apply_thread_affinity(flac_writer_t *w) {
    (void)w;
    return FLAC_WRITER_ERR_DISABLED;
}

#endif // LIBFLAC_ENABLED
