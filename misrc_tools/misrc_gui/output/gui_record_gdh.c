/*
 * GDH fork only: the parts of the record path that upstream's gui_record.c
 * does not have, kept out of that file so a sync touches it as little as
 * possible. #included by gui_record.c after its log and naming helpers (it
 * uses them as statics); NOT a separate meson source.
 *
 *   - USB reference video (gui_video_record.c) and closed captions
 *     (gui_cc_record.c): preflight before any file opens, start after the RF
 *     writers run, finish before the FLAC finish.
 *   - Capture metadata (core/gui_capture_meta.c): latched at record start, the
 *     "Capture metadata <key>:" block in the capture log, the RF FLAC tags at
 *     encoder init and the {stem}_capture_meta.json sidecar (start + finalize).
 *     Independent of upstream's Ingest metadata block (Reece, 2026-12-01).
 *   - The overflow spill directory: a LOCAL disk (record_spill_dir, else the
 *     output folder if local, else ~/.cache/misrc_gui/spill), resolved on the
 *     main thread at record start; upstream opened its spill in the output
 *     folder from the capture thread, and NFS output lost data that way
 *     (Martin Luther 1953).
 *
 * Thread: everything here runs on the main thread except gui_record_gdh_spill_dir
 * (read by the producer; written only before the producers are enabled) and
 * the finalize hooks, which run on upstream's finalize thread while no
 * recording can start (upstream gates start on gui_record_is_finalizing()).
 */

#include "gui_video_record.h"
#include "gui_cc_record.h"
#include "gui_capture_sidecar.h"
#include "../input/gui_dongle_hold.h"
#include "../input/gui_preview_v4l2.h"
#include "../core/gui_capture_meta.h"
#include "../streaming/gui_alsa_device.h"
#include <dirent.h>      /* the capture-meta selftest walks its scratch dirs */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#if defined(_WIN32) || defined(_WIN64)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <sys/types.h>
#include <unistd.h>     /* getpid, rmdir (capture-meta selftest) */
#if defined(__APPLE__)
#include <sys/mount.h>
#include <sys/param.h>
#else
#include <sys/vfs.h>
#endif
#endif

typedef struct {
    gui_app_t *app;
    bool use_flac;
    bool capture_a, capture_b;
    char path_a[GUI_RECORD_PATH_MAX], path_b[GUI_RECORD_PATH_MAX];
    gui_capture_meta_t meta;
    char stem[GUI_RECORD_PATH_MAX];
    char sidecar_path[GUI_RECORD_PATH_MAX + 64];
    char started_at[32];
    char ended_at[32];
    double start_mono_s, stop_mono_s;
    char output_path[FILE_PATH_MAX];
    char base_name[MAX_FILENAME_LEN];
    char device_name[128];
    char device_type[32];
    char computer_name[128];
    uint8_t rf_bits_a, rf_bits_b;
    uint64_t rf_rate_hz_a, rf_rate_hz_b;
    char audio_names[GUI_CAPTURE_SIDECAR_AUDIO_COUNT][MAX_FILENAME_LEN];
    bool video_started;
    double video_fps;                /* nominal: frames written / this = seconds covered */
    char path_video[GUI_RECORD_PATH_MAX];
    char video_start_msg[1024];
    bool cc_started;
    char path_cc[GUI_RECORD_PATH_MAX];
    char cc_start_msg[480];
    flac_writer_tag_t tags[2][6];
    char spill_dir[FILE_PATH_MAX];
} gui_record_gdh_t;

static gui_record_gdh_t s_gdh;

/* The captions dongle's nodes, held while the caption ffmpeg runs, or closing
 * the preview would stop the captions (gui_dongle_hold.h). Not in s_gdh, whose
 * memset at the next preflight would lose open descriptors. Opened on the main
 * thread, closed by the finalize thread; no recording starts in between. */
static gui_dongle_hold_t s_cc_hold;

/* A reference video this much shorter than the recording lost its source. Its
 * start and stop normally differ from the RF's by well under a second. */
#define GDH_VIDEO_SHORT_S 5.0

/* ---- small helpers ------------------------------------------------------ */

/* {output_path}/{base}_{dateTag}: the stem the capture-meta sidecar
 * ({stem}_capture_meta.json) is named from. */
static void gui_record_gdh_build_stem(const gui_app_t *app, char *dst, size_t dst_len) {
    if (!dst || dst_len == 0) return;
    dst[0] = '\0';
    if (!app) return;
    const char *base_src = app->settings.output_base_name[0] ? app->settings.output_base_name : "capture";
    char base_name[128];
    sanitize_tag(base_name, sizeof(base_name), base_src);
    if (!base_name[0]) snprintf(base_name, sizeof(base_name), "%s", "capture");

    char date_tag[32] = {0};
    bool have = false;
    if (s_gdh.capture_a && s_gdh.path_a[0]) {
        have = gui_record_extract_timestamp_token(s_gdh.path_a, date_tag, sizeof(date_tag));
    }
    if (!have && s_gdh.capture_b && s_gdh.path_b[0]) {
        have = gui_record_extract_timestamp_token(s_gdh.path_b, date_tag, sizeof(date_tag));
    }
    if (!have && app->capture_timestamp[0]) {
        snprintf(date_tag, sizeof(date_tag), "%s", app->capture_timestamp);
    }
    if (!date_tag[0]) gui_record_build_system_timestamp(date_tag, sizeof(date_tag));
    if (!date_tag[0]) snprintf(date_tag, sizeof(date_tag), "%s", "session");
    snprintf(dst, dst_len, "%s/%s_%s", app->settings.output_path, base_name, date_tag);
}

/* UTC "YYYY-MM-DDTHH:MM:SSZ" for the sidecar ("" if the clock fails). */
static void gui_record_gdh_utc_iso8601(char *dst, size_t dst_len) {
    if (!dst || dst_len == 0) return;
    dst[0] = '\0';
    time_t t = time(NULL);
    if (t == (time_t)-1) return;
    struct tm tmv;
#if defined(_WIN32) || defined(_WIN64)
    if (gmtime_s(&tmv, &t) != 0) return;
#else
    if (!gmtime_r(&t, &tmv)) return;
#endif
    snprintf(dst, dst_len, "%04d-%02d-%02dT%02d:%02d:%02dZ",
             tmv.tm_year + 1900, tmv.tm_mon + 1, tmv.tm_mday,
             tmv.tm_hour, tmv.tm_min, tmv.tm_sec);
}

/* A monotonic clock that works without a window (raylib's GetTime() reads 0
 * in the headless modes), for the sidecar's capture_seconds. */
static double gui_record_gdh_mono_seconds(void) {
#if defined(_WIN32) || defined(_WIN64)
    return (double)GetTickCount64() / 1000.0;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0.0;
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
#endif
}

/* ---- the overflow spill directory ---------------------------------------- */

typedef enum { GDH_FS_UNKNOWN, GDH_FS_LOCAL, GDH_FS_NETWORK, GDH_FS_RAM } gui_record_gdh_fs_t;

static gui_record_gdh_fs_t gui_record_gdh_fs_kind(const char *path, char *name, size_t name_size) {
    if (name && name_size) name[0] = '\0';
    if (!path || !path[0]) return GDH_FS_UNKNOWN;
#if defined(_WIN32) || defined(_WIN64)
    if ((path[0] == '\\' && path[1] == '\\') || (path[0] == '/' && path[1] == '/')) {
        if (name && name_size) snprintf(name, name_size, "unc");
        return GDH_FS_NETWORK;
    }
    wchar_t *wide = file_utf8_to_wide(path);
    if (!wide) return GDH_FS_UNKNOWN;
    wchar_t root[MAX_PATH + 1];
    BOOL got = GetVolumePathNameW(wide, root, MAX_PATH);
    free(wide);
    if (!got) return GDH_FS_UNKNOWN;
    UINT type = GetDriveTypeW(root);
    switch (type) {
        case DRIVE_REMOTE:
            if (name && name_size) snprintf(name, name_size, "remote");
            return GDH_FS_NETWORK;
        case DRIVE_RAMDISK:
            if (name && name_size) snprintf(name, name_size, "ramdisk");
            return GDH_FS_RAM;
        case DRIVE_FIXED:
        case DRIVE_REMOVABLE:
            if (name && name_size) snprintf(name, name_size, "%s", type == DRIVE_FIXED ? "fixed" : "removable");
            return GDH_FS_LOCAL;
        default:
            if (name && name_size) snprintf(name, name_size, "drive-type-%u", (unsigned)type);
            return GDH_FS_UNKNOWN;
    }
#elif defined(__APPLE__)
    struct statfs st;
    if (statfs(path, &st) != 0) return GDH_FS_UNKNOWN;
    if (name && name_size) snprintf(name, name_size, "%s", st.f_fstypename);
    if (strcmp(st.f_fstypename, "nfs") == 0 || strcmp(st.f_fstypename, "smbfs") == 0 ||
        strcmp(st.f_fstypename, "afpfs") == 0 || strcmp(st.f_fstypename, "webdav") == 0 ||
        strcmp(st.f_fstypename, "cifs") == 0 || strcmp(st.f_fstypename, "ftp") == 0 ||
        strncmp(st.f_fstypename, "osxfuse", 7) == 0 || strncmp(st.f_fstypename, "macfuse", 7) == 0) {
        return GDH_FS_NETWORK;
    }
    return (st.f_flags & MNT_LOCAL) ? GDH_FS_LOCAL : GDH_FS_NETWORK;
#else
    struct statfs st;
    if (statfs(path, &st) != 0) return GDH_FS_UNKNOWN;
    static const struct { unsigned long magic; const char *name; gui_record_gdh_fs_t kind; } k[] = {
        { 0x6969UL,     "nfs",      GDH_FS_NETWORK },
        { 0x517BUL,     "smb",      GDH_FS_NETWORK },
        { 0xFE534D42UL, "smb2",     GDH_FS_NETWORK },
        { 0xFF534D42UL, "cifs",     GDH_FS_NETWORK },
        { 0x65735546UL, "fuse",     GDH_FS_NETWORK },
        { 0x01021997UL, "9p",       GDH_FS_NETWORK },
        { 0x00C36400UL, "ceph",     GDH_FS_NETWORK },
        { 0x5346414FUL, "afs",      GDH_FS_NETWORK },
        { 0x01021994UL, "tmpfs",    GDH_FS_RAM },
        { 0x858458F6UL, "ramfs",    GDH_FS_RAM },
        { 0x9123683EUL, "btrfs",    GDH_FS_LOCAL },
        { 0xEF53UL,     "ext4",     GDH_FS_LOCAL },
        { 0x58465342UL, "xfs",      GDH_FS_LOCAL },
        { 0xF2F52010UL, "f2fs",     GDH_FS_LOCAL },
        { 0x2FC12FC1UL, "zfs",      GDH_FS_LOCAL },
        { 0x2011BAB0UL, "exfat",    GDH_FS_LOCAL },
        { 0x4D44UL,     "vfat",     GDH_FS_LOCAL },
        { 0x5346544EUL, "ntfs",     GDH_FS_LOCAL },
        { 0x7366746EUL, "ntfs3",    GDH_FS_LOCAL },
        { 0x794C7630UL, "overlay",  GDH_FS_LOCAL },
        { 0x3153464AUL, "jfs",      GDH_FS_LOCAL },
        { 0x52654973UL, "reiserfs", GDH_FS_LOCAL },
        { 0xCA451A4EUL, "bcachefs", GDH_FS_LOCAL },
    };
    unsigned long magic = (unsigned long)(uint32_t)st.f_type;
    for (size_t i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
        if (k[i].magic == magic) {
            if (name && name_size) snprintf(name, name_size, "%s", k[i].name);
            return k[i].kind;
        }
    }
    if (name && name_size) snprintf(name, name_size, "0x%lX", magic);
    return GDH_FS_UNKNOWN;
#endif
}

static const char *gui_record_gdh_fs_word(gui_record_gdh_fs_t k) {
    switch (k) {
        case GDH_FS_LOCAL:   return "local";
        case GDH_FS_NETWORK: return "network";
        case GDH_FS_RAM:     return "RAM";
        default:             return "unknown";
    }
}

static bool gui_record_gdh_mkdirs(const char *path) {
    char buf[FILE_PATH_MAX];
    snprintf(buf, sizeof(buf), "%s", path);
    size_t n = strlen(buf);
    for (size_t i = 1; i <= n; i++) {
        if (buf[i] == '/' || buf[i] == '\\' || buf[i] == '\0') {
            char c = buf[i];
            buf[i] = '\0';
            if (!(i == 2 && buf[1] == ':')) {
                bool is_dir = false;
                if (!file_path_info_utf8(buf, NULL, &is_dir)) {
                    (void)file_mkdir_utf8(buf, 0700);
                }
            }
            buf[i] = c;
        }
    }
    bool is_dir = false;
    return file_path_info_utf8(path, NULL, &is_dir) && is_dir;
}

static bool gui_record_gdh_cache_spill_dir(char *out, size_t out_size) {
    char *base = NULL;
#if defined(_WIN32) || defined(_WIN64)
    base = file_getenv_utf8("LOCALAPPDATA");
    if (base && base[0]) snprintf(out, out_size, "%s\\misrc_gui\\spill", base);
#elif defined(__APPLE__)
    base = file_getenv_utf8("HOME");
    if (base && base[0]) snprintf(out, out_size, "%s/Library/Caches/misrc_gui/spill", base);
#else
    base = file_getenv_utf8("XDG_CACHE_HOME");
    if (base && base[0]) {
        snprintf(out, out_size, "%s/misrc_gui/spill", base);
    } else {
        free(base);
        base = file_getenv_utf8("HOME");
        if (base && base[0]) snprintf(out, out_size, "%s/.cache/misrc_gui/spill", base);
    }
#endif
    bool ok = base && base[0];
    free(base);
    return ok && gui_record_gdh_mkdirs(out);
}

/* Main thread, at record start: pick the overflow spill directory. Empty =
 * no local disk found; the spill then falls back to TMPDIR (upstream's own
 * fallback), never to a network output folder. */
static void gui_record_gdh_resolve_spill_dir(gui_app_t *app) {
    char fs[32] = {0}, out_fs[32] = {0};
    gui_record_gdh_fs_t out_kind = gui_record_gdh_fs_kind(app->settings.output_path, out_fs, sizeof(out_fs));
    s_gdh.spill_dir[0] = '\0';
    const char *want = app->settings.record_spill_dir;
    if (want[0]) {
        gui_record_gdh_fs_t k = gui_record_gdh_fs_kind(want, fs, sizeof(fs));
        if (k == GDH_FS_LOCAL) {
            snprintf(s_gdh.spill_dir, sizeof(s_gdh.spill_dir), "%s", want);
        } else {
            fprintf(stderr, "[RECORD] record_spill_dir %s is not a usable local disk (%s, %s); choosing automatically\n",
                    want, gui_record_gdh_fs_word(k), fs[0] ? fs : "not found");
        }
    }
    if (!s_gdh.spill_dir[0] && out_kind == GDH_FS_LOCAL) {
        snprintf(s_gdh.spill_dir, sizeof(s_gdh.spill_dir), "%s", app->settings.output_path);
    }
    if (!s_gdh.spill_dir[0]) {
        char cache[FILE_PATH_MAX];
        if (gui_record_gdh_cache_spill_dir(cache, sizeof(cache)) &&
            gui_record_gdh_fs_kind(cache, fs, sizeof(fs)) == GDH_FS_LOCAL) {
            snprintf(s_gdh.spill_dir, sizeof(s_gdh.spill_dir), "%s", cache);
        }
    }
    fprintf(stderr, "[RECORD] Overflow spill: %s (output %s is %s, %s)\n",
            s_gdh.spill_dir[0] ? s_gdh.spill_dir : "TMPDIR (no local disk found)",
            app->settings.output_path, gui_record_gdh_fs_word(out_kind), out_fs[0] ? out_fs : "?");
}

/* Producer thread (spill open): the directory resolved at record start. */
static const char *gui_record_gdh_spill_dir(void) {
    return s_gdh.spill_dir;
}

/* ---- overwrite check: the Video and Captions outputs --------------------- */

/* Fills the two extra output slots the overwrite check walks after upstream's
 * RF + audio outputs (gui_record_check_output_paths). */
static void gui_record_gdh_extra_outputs(const gui_app_t *app, bool hifi,
                                         const char *names[GUI_RECORD_GDH_EXTRA_OUTPUTS],
                                         bool enabled[GUI_RECORD_GDH_EXTRA_OUTPUTS],
                                         const char *labels[GUI_RECORD_GDH_EXTRA_OUTPUTS]) {
    names[0] = app->settings.video_filename;
    enabled[0] = !hifi && app->settings.video_record_enabled;
    labels[0] = "Video";
    names[1] = app->settings.usbref_cc_filename;
    enabled[1] = !hifi && app->settings.usbref_cc_enabled;
    labels[1] = "Captions";
}

/* ---- record start --------------------------------------------------------- */

/* Main thread, before any output file opens: refuse a start the reference
 * video or the captions could not honour, then latch the capture metadata and
 * the sidecar's start facts. Returns false (status set) to refuse. */
static bool gui_record_gdh_preflight(gui_app_t *app, const char *path_a, const char *path_b) {
    memset(&s_gdh, 0, sizeof(s_gdh));
    s_gdh.app = app;

    if (app->settings.video_record_enabled) {
        gui_video_record_set_ffmpeg_path(app->settings.ffmpeg_path);
        if (!gui_video_record_probe()) {
            gui_app_set_status(app, "Reference video is on but ffmpeg was not found. "
                                    "Set ffmpeg_path in Settings, or turn Reference video off.");
            return false;
        }
        preview_status_t pv = gui_preview_get_status();
        if (pv.state == PREVIEW_STATE_UNSUPPORTED) {
            gui_app_set_status(app, "Reference video requires Linux/V4L2 and is not available "
                                    "in this build. Turn Reference video off to record.");
            return false;
        }
        if (pv.state == PREVIEW_STATE_DISCONNECTED || pv.state == PREVIEW_STATE_NO_DEVICE) {
            /* Connect on demand: requiring a panel to be open would block an
             * RF capture for a reason that has nothing to do with the RF. */
            if (gui_preview_connect() != 0) {
                pv = gui_preview_get_status();
                char msg[320];
                snprintf(msg, sizeof(msg),
                         "Reference video is on but the preview device could not be opened: %s. "
                         "Turn Reference video off to record without it.",
                         pv.err_text[0] ? pv.err_text : "no device");
                gui_app_set_status(app, msg);
                return false;
            }
            pv = gui_preview_get_status();
        }
        if (pv.state == PREVIEW_STATE_POPPED_OUT) {
            char msg[320];
            snprintf(msg, sizeof(msg),
                     "Reference video is on but the preview is in a separate window (pid %d). "
                     "Bring it back, or turn Reference video off.", pv.child_pid);
            gui_app_set_status(app, msg);
            return false;
        }
        /* STALLED is accepted: no frame for a few seconds is a paused tape as
         * often as a fault. */
        if (pv.state != PREVIEW_STATE_STREAMING && pv.state != PREVIEW_STATE_STALLED &&
            pv.state != PREVIEW_STATE_CONNECTING) {
            char msg[320];
            snprintf(msg, sizeof(msg),
                     "Reference video is on but the preview is not running: %s. "
                     "Turn Reference video off to record without it.",
                     pv.err_text[0] ? pv.err_text : "not connected");
            gui_app_set_status(app, msg);
            return false;
        }
    }

    /* Captions need no picture: the VBI node is a separate fd. */
    if (app->settings.usbref_cc_enabled) {
        gui_video_record_set_ffmpeg_path(app->settings.ffmpeg_path);
        gui_cc_record_set_ffmpeg(gui_video_record_cc_ffmpeg_path());
        gui_cc_record_set_preview_device(app->settings.usbref_device_path);
        gui_cc_record_set_device(app->settings.usbref_cc_vbi_device);
        gui_cc_record_invalidate_probe();   /* a stale OK must not arm a recording */
        if (gui_cc_record_probe() != CC_PROBE_OK) {
            char msg[380];
            snprintf(msg, sizeof(msg),
                     "Closed captions are on but cannot start: %s. "
                     "Turn Closed captions off to record without them.",
                     gui_cc_record_probe_hint());
            gui_app_set_status(app, msg);
            return false;
        }
    }

    s_gdh.use_flac = app->settings.use_flac;
    s_gdh.capture_a = app->settings.capture_a;
    s_gdh.capture_b = app->settings.capture_b;
    if (s_gdh.capture_a && path_a) snprintf(s_gdh.path_a, sizeof(s_gdh.path_a), "%s", path_a);
    if (s_gdh.capture_b && path_b) snprintf(s_gdh.path_b, sizeof(s_gdh.path_b), "%s", path_b);

    /* Latched now: nothing the operator does after this reaches these files. */
    gui_capture_meta_snapshot(&s_gdh.meta);
    gui_record_gdh_build_stem(app, s_gdh.stem, sizeof(s_gdh.stem));
    snprintf(s_gdh.sidecar_path, sizeof(s_gdh.sidecar_path), "%s%s", s_gdh.stem,
             GUI_CAPTURE_SIDECAR_SUFFIX);
    gui_record_gdh_utc_iso8601(s_gdh.started_at, sizeof(s_gdh.started_at));
    s_gdh.start_mono_s = gui_record_gdh_mono_seconds();
    snprintf(s_gdh.output_path, sizeof(s_gdh.output_path), "%s", app->settings.output_path);
    snprintf(s_gdh.base_name, sizeof(s_gdh.base_name), "%s",
             app->settings.output_base_name[0] ? app->settings.output_base_name : "capture");
    if (app->selected_device >= 0 && app->selected_device < app->device_count) {
        snprintf(s_gdh.device_name, sizeof(s_gdh.device_name), "%s",
                 app->devices[app->selected_device].name);
    } else {
        snprintf(s_gdh.device_name, sizeof(s_gdh.device_name), "%s", "unknown");
    }
    snprintf(s_gdh.device_type, sizeof(s_gdh.device_type), "%s", gui_record_device_type_name(app));
    gui_record_get_host_name(s_gdh.computer_name, sizeof(s_gdh.computer_name));
    const bool audio_on[GUI_CAPTURE_SIDECAR_AUDIO_COUNT] = {
        app->settings.enable_audio_4ch, app->settings.enable_audio_2ch_12,
        app->settings.enable_audio_2ch_34, app->settings.enable_audio_1ch[0],
        app->settings.enable_audio_1ch[1], app->settings.enable_audio_1ch[2],
        app->settings.enable_audio_1ch[3],
    };
    const char *audio_name[GUI_CAPTURE_SIDECAR_AUDIO_COUNT] = {
        app->settings.audio_4ch_filename, app->settings.audio_2ch_12_filename,
        app->settings.audio_2ch_34_filename, app->settings.audio_1ch_filenames[0],
        app->settings.audio_1ch_filenames[1], app->settings.audio_1ch_filenames[2],
        app->settings.audio_1ch_filenames[3],
    };
    for (int i = 0; i < GUI_CAPTURE_SIDECAR_AUDIO_COUNT; i++) {
        if (audio_on[i] && audio_name[i][0]) {
            snprintf(s_gdh.audio_names[i], sizeof(s_gdh.audio_names[i]), "%s", audio_name[i]);
        }
    }
    gui_record_gdh_resolve_spill_dir(app);
    return true;
}

/* An RF output's format, for the sidecar (FLAC or RAW open). */
static void gui_record_gdh_note_rf(int channel, uint8_t bits, uint64_t rate_hz) {
    if (channel == 0) { s_gdh.rf_bits_a = bits; s_gdh.rf_rate_hz_a = rate_hz; }
    else              { s_gdh.rf_bits_b = bits; s_gdh.rf_rate_hz_b = rate_hz; }
}

/* RF FLAC tags written at encoder init (so a crash keeps the link). No notes:
 * the sidecar carries them. The array lives in s_gdh until the next start. */
static void gui_record_gdh_flac_tags(int channel, flac_writer_config_t *config) {
    if (!config || channel < 0 || channel > 1) return;
    flac_writer_tag_t *t = s_gdh.tags[channel];
    size_t n = 0;
    t[n++] = (flac_writer_tag_t){ "MISRC_ASSET_ID", s_gdh.meta.asset_id };
    t[n++] = (flac_writer_tag_t){ "MISRC_CLIENT_ID", s_gdh.meta.client_id };
    if (s_gdh.meta.linked) {
        t[n++] = (flac_writer_tag_t){ "MISRC_ASSET_LABEL", s_gdh.meta.label };
    }
    t[n++] = (flac_writer_tag_t){ "MISRC_CAPTURE_LINKED", s_gdh.meta.linked ? "true" : "false" };
    t[n++] = (flac_writer_tag_t){ "MISRC_CAPTURE_META", gui_capture_sidecar_basename(s_gdh.sidecar_path) };
    t[n++] = (flac_writer_tag_t){ "MISRC_RF_CHANNEL", channel == 0 ? "A" : "B" };
    config->initial_tags = t;
    config->initial_tag_count = n;
}

static void gui_record_gdh_check_dropped_tags(gui_app_t *app, flac_writer_t *writer, char channel) {
    size_t dropped = writer ? flac_writer_initial_tags_dropped(writer) : 0;
    if (dropped > 0) {
        char msg[160];
        snprintf(msg, sizeof(msg), "RF %c: %zu capture-metadata FLAC tag(s) refused at encoder init "
                 "(the sidecar still carries them)", channel, dropped);
        gui_record_log_capture_event(app, "WARN", msg, GUI_ERROR_CLASS_NONE, 0);
    }
}

/* The capture-metadata block of the capture log, one line per key, after
 * upstream's Ingest metadata block (the two are independent). Caller
 * holds the log lock. */
static void gui_record_gdh_log_meta_block(void) {
    const gui_capture_meta_t *m = &s_gdh.meta;
    /* Notes can be 8191 bytes and every byte can escape to four. */
    size_t cap = 4 * GUI_META_NOTES_CAP + 64;
    char *val = malloc(cap);
    char *msg = malloc(cap + 64);
    if (!val || !msg) {
        free(val);
        free(msg);
        gui_record_log_write_line_locked("WARN", "Capture metadata: out of memory, block not written");
        return;
    }
    snprintf(msg, cap + 64, "Capture metadata %s: %s", "linked", m->linked ? "true" : "false");
    gui_record_log_write_line_locked("INFO", msg);
    size_t n = 0;
    const gui_capture_meta_field_t *f = gui_capture_meta_fields(&n);
    for (size_t i = 0; i < n; i++) {
        gui_capture_meta_format_log_value(m, &f[i], val, cap);
        snprintf(msg, cap + 64, "Capture metadata %s: %s", f[i].key, val);
        gui_record_log_write_line_locked("INFO", msg);
    }
    snprintf(msg, cap + 64, "Capture metadata %s: %s", "operator_source",
             gui_capture_meta_operator_source_name(m->operator_source));
    gui_record_log_write_line_locked("INFO", msg);
    bool req_a = false, req_b = false;
    if (gui_capture_meta_rf_request(m, &req_a, &req_b)) {
        snprintf(msg, cap + 64, "Capture metadata %s: A=%s B=%s", "rf_channels_requested",
                 req_a ? "on" : "off", req_b ? "on" : "off");
        gui_record_log_write_line_locked("INFO", msg);
        snprintf(msg, cap + 64, "Capture metadata %s: A=%s B=%s", "rf_channels_recorded",
                 s_gdh.capture_a ? "on" : "off", s_gdh.capture_b ? "on" : "off");
        gui_record_log_write_line_locked("INFO", msg);
    }
    const char *sidecar = gui_capture_sidecar_basename(s_gdh.sidecar_path);
    snprintf(msg, cap + 64, "Capture metadata %s: %s", "sidecar",
             (sidecar && sidecar[0]) ? sidecar : "(empty)");
    gui_record_log_write_line_locked("INFO", msg);
    free(val);
    free(msg);
}

/* Spawn the reference-video encoder and the caption sidecar. Called after the
 * RF writer threads run and before the producer is enabled, in both the FLAC
 * and RAW paths. Never fatal: preflight is where a missing encoder refuses. */
static void gui_record_gdh_start_children(gui_app_t *app) {
    s_gdh.video_start_msg[0] = '\0';
    s_gdh.cc_start_msg[0] = '\0';
    if (app->settings.video_record_enabled) {
        preview_status_t pv = gui_preview_get_status();
        uint32_t pitch = gui_preview_negotiated_pitch();
        if (pitch == 0) pitch = pv.width * 2;
        char path[GUI_RECORD_PATH_MAX];
        snprintf(path, sizeof(path), "%s/%s", app->settings.output_path, app->settings.video_filename);
        /* Hold the stream for the whole recording, so closing the preview
         * panel stops the picture without stopping the file. */
        gui_preview_hold_acquire();
        char audio_dev[128] = "";
        char audio_off[160] = "";
        if (!app->settings.usbref_audio_enabled) {
            snprintf(audio_off, sizeof(audio_off), "turned off in the USB Reference settings");
        } else if (app->settings.usbref_rtsp_audio_device[0]) {
            snprintf(audio_dev, sizeof(audio_dev), "%s", app->settings.usbref_rtsp_audio_device);
        } else if (gui_alsa_resolve_for_video_device(app->settings.usbref_device_path,
                                                     audio_dev, sizeof(audio_dev)) != 0) {
            snprintf(audio_off, sizeof(audio_off), "no ALSA card on %s's USB port",
                     app->settings.usbref_device_path[0] ? app->settings.usbref_device_path
                                                          : "the dongle");
        }
        video_encode_opts_t enc;
        char enc_summary[128];
        gui_video_encode_opts_from_settings(&app->settings, &enc);
        gui_video_encode_summary(&enc, enc_summary, sizeof(enc_summary));
        char err[256] = {0};
        if (gui_video_record_start(path, &enc, pv.width, pv.height, pitch,
                                   pv.fps_num, pv.fps_den, audio_dev, err, sizeof(err)) != 0) {
            gui_preview_hold_release();
            char msg[320];
            snprintf(msg, sizeof(msg), "Reference video failed to start: %s", err);
            gui_record_log_capture_event(app, "ERROR", msg, GUI_ERROR_CLASS_SYSTEM, 1);
            gui_app_set_status(app, msg);
        } else {
            s_gdh.video_started = true;
            s_gdh.video_fps = pv.fps_den ? (double)pv.fps_num / pv.fps_den : 0.0;
            snprintf(s_gdh.path_video, sizeof(s_gdh.path_video), "%s", path);
            gui_app_set_status(app, "Reference video recording started");
            snprintf(s_gdh.video_start_msg, sizeof(s_gdh.video_start_msg),
                     "Reference video started: %s (%s, %ux%u @ %.2f fps; audio %s%s)",
                     path, enc_summary, pv.width, pv.height,
                     pv.fps_den ? (double)pv.fps_num / pv.fps_den : 0.0,
                     audio_dev[0] ? audio_dev : "off: ",
                     audio_dev[0] ? ", 48 kHz stereo FLAC" : audio_off);
        }
    }
    if (app->settings.usbref_cc_enabled) {
        char path[GUI_RECORD_PATH_MAX];
        snprintf(path, sizeof(path), "%s/%s", app->settings.output_path, app->settings.usbref_cc_filename);
        char err[256] = {0};
        gui_dongle_hold_open(&s_cc_hold, app->settings.usbref_cc_vbi_device[0]
                                             ? app->settings.usbref_cc_vbi_device
                                             : gui_cc_record_device());
        if (gui_cc_record_start(app->settings.usbref_cc_vbi_device, path, err, sizeof(err)) != 0) {
            gui_dongle_hold_close(&s_cc_hold);
            char msg[320];
            snprintf(msg, sizeof(msg), "Closed captions failed to start: %s", err);
            gui_record_log_capture_event(app, "ERROR", msg, GUI_ERROR_CLASS_SYSTEM, 1);
            gui_app_set_status(app, msg);
        } else {
            s_gdh.cc_started = true;
            snprintf(s_gdh.path_cc, sizeof(s_gdh.path_cc), "%s", path);
            gui_cc_record_status_t cs = gui_cc_record_get_status();
            gui_app_set_status(app, "Closed-caption recording started");
            snprintf(s_gdh.cc_start_msg, sizeof(s_gdh.cc_start_msg),
                     "Closed captions started: %s (device %s, spawn %.2fs; "
                     "about one frame behind the RF, not frame-accurate)",
                     path, cs.device, cs.start_offset_s);
        }
    }
}

/* Emit what the spawns stashed; called once the capture log is open (the RAW
 * path opens it after the spawns). */
static void gui_record_gdh_flush_start_logs(gui_app_t *app) {
    if (!s_capture_log_file) return;
    if (s_gdh.video_start_msg[0]) {
        gui_record_log_capture_event(app, "INFO", s_gdh.video_start_msg, GUI_ERROR_CLASS_NONE, 0);
        s_gdh.video_start_msg[0] = '\0';
    }
    if (s_gdh.cc_start_msg[0]) {
        gui_record_log_capture_event(app, "INFO", s_gdh.cc_start_msg, GUI_ERROR_CLASS_NONE, 0);
        s_gdh.cc_start_msg[0] = '\0';
    }
}

/* ---- the sidecar ------------------------------------------------------------ */

typedef struct {
    bool have_samples_a, have_samples_b;
    uint64_t samples_a, samples_b;
    uint64_t drops, waits;
    bool complete;          /* the recording verdict */
    uint64_t source_loss;   /* input loss reported while it recorded */
} gui_record_gdh_end_t;

/* Write (or rewrite) the capture-meta sidecar. A failure is a WARN in the
 * capture log and the status bar; it never stops a recording. */
static bool gui_record_gdh_write_sidecar(bool complete, const gui_record_gdh_end_t *end) {
    if (!s_gdh.sidecar_path[0]) return false;
    gui_capture_sidecar_t s;
    memset(&s, 0, sizeof(s));
    s.complete = complete;
    s.meta = &s_gdh.meta;
    s.misrc_gui_version = MIRSC_TOOLS_VERSION;
    s.computer_name = s_gdh.computer_name;
    s.device_name = s_gdh.device_name;
    s.device_type = s_gdh.device_type;
    s.capture_format = s_gdh.use_flac ? "FLAC" : "RAW";
    s.started_at = s_gdh.started_at[0] ? s_gdh.started_at : NULL;
    s.output_path = s_gdh.output_path;
    s.base_name = s_gdh.base_name;
    s.log_file = s_capture_log_path[0] ? gui_capture_sidecar_basename(s_capture_log_path) : NULL;
    s.rf_recorded_a = s_gdh.capture_a;
    s.rf_recorded_b = s_gdh.capture_b;

    const char *paths[2] = { s_gdh.path_a, s_gdh.path_b };
    bool on[2] = { s_gdh.capture_a, s_gdh.capture_b };
    uint8_t bits[2] = { s_gdh.rf_bits_a, s_gdh.rf_bits_b };
    uint64_t rates[2] = { s_gdh.rf_rate_hz_a, s_gdh.rf_rate_hz_b };
    gui_capture_sidecar_rf_t *rf[2] = { &s.rf_a, &s.rf_b };
    for (int c = 0; c < 2; c++) {
        if (!on[c] || !paths[c][0]) continue;
        rf[c]->name = gui_capture_sidecar_basename(paths[c]);
        rf[c]->bits = bits[c];
        rf[c]->sample_rate_hz = rates[c];
        if (!complete || !end) continue;
        uint64_t bytes = 0;
        bool is_dir = false;
        if (file_path_info_utf8(paths[c], &bytes, &is_dir) && !is_dir) {
            rf[c]->have_bytes = true;
            rf[c]->bytes = bytes;
        }
        bool have = c == 0 ? end->have_samples_a : end->have_samples_b;
        uint64_t samples = c == 0 ? end->samples_a : end->samples_b;
        if (have) {
            rf[c]->have_samples = true;
            rf[c]->samples = samples;
        } else if (!s_gdh.use_flac && rf[c]->have_bytes) {
            /* RAW: the file is the samples, 1 or 2 bytes each. */
            rf[c]->have_samples = true;
            rf[c]->samples = rf[c]->bytes / (bits[c] == 8 ? 1u : 2u);
        }
    }
    s.video = s_gdh.path_video[0] ? gui_capture_sidecar_basename(s_gdh.path_video) : NULL;
    s.closed_captions = s_gdh.path_cc[0] ? gui_capture_sidecar_basename(s_gdh.path_cc) : NULL;
    for (int i = 0; i < GUI_CAPTURE_SIDECAR_AUDIO_COUNT; i++) {
        if (!s_gdh.audio_names[i][0]) continue;
        /* Listed only once the file exists: an enabled output on a device
         * with no audio never makes one. */
        char full[MAX_FILENAME_LEN * 2 + FILE_PATH_MAX];
        snprintf(full, sizeof(full), "%s/%s", s_gdh.output_path, s_gdh.audio_names[i]);
        bool is_dir = false;
        if (file_path_info_utf8(full, NULL, &is_dir) && !is_dir) s.audio[i] = s_gdh.audio_names[i];
    }
    if (complete) {
        s.ended_at = s_gdh.ended_at[0] ? s_gdh.ended_at : NULL;
        s.have_capture_seconds = s_gdh.stop_mono_s > 0.0;
        s.capture_seconds = s_gdh.stop_mono_s - s_gdh.start_mono_s;
        if (end) {
            s.have_result = true;
            s.drops = end->drops;
            s.waits = end->waits;
            s.result_complete = end->complete;
            s.source_loss = end->source_loss;
        }
        /* The audio-vs-RF start skew, for the toolkit's alignment: null
         * when this recording did not measure it. */
        gui_stream_sync_result_t sync_result;
        gui_stream_sync_result(&sync_result);
        if (sync_result.measured) {
            gui_capture_sidecar_stream_sync_t *ss = &s.stream_sync;
            s.have_stream_sync = true;
            ss->usable = sync_result.usable;
            ss->reason = sync_result.reason;
            ss->audio_minus_rf_ns = sync_result.audio_minus_rf_ns;
            ss->audio_minus_rf_audio_samples = sync_result.audio_minus_rf_audio_samples;
            ss->rf_method = sync_result.rf_method;
            ss->audio_method = sync_result.audio_method;
            ss->rf_anchors = sync_result.rf_anchors;
            ss->audio_anchors = sync_result.audio_anchors;
            ss->rf_jitter_ns = sync_result.rf_jitter_ns;
            ss->audio_jitter_ns = sync_result.audio_jitter_ns;
        }
    }

    size_t len = 0;
    char *text = gui_capture_sidecar_format_alloc(&s, &len);
    char err[384] = {0};
    bool ok = text && gui_capture_sidecar_write_atomic(s_gdh.sidecar_path, text, len, err, sizeof(err));
    free(text);
    if (!ok) {
        gui_record_log_writef("WARN", "Capture metadata sidecar not written (%s): %s",
                              complete ? "complete" : "recording",
                              err[0] ? err : "out of memory");
        if (s_gdh.app) {
            gui_app_set_status(s_gdh.app, "Capture metadata sidecar not written (see the capture log); "
                                          "the recording continues");
        }
    }
    return ok;
}

/* Main thread, at each successful record start (FLAC, RAW and Hi-Fi). */
static void gui_record_gdh_started(gui_app_t *app) {
    /* RAW: the rate the file holds (FLAC noted it at encoder init). */
    for (int c = 0; c < 2; c++) {
        bool on = c == 0 ? s_gdh.capture_a : s_gdh.capture_b;
        uint64_t have = c == 0 ? s_gdh.rf_rate_hz_a : s_gdh.rf_rate_hz_b;
        if (!on || have) continue;
        bool resample = c == 0 ? app->settings.enable_resample_a : app->settings.enable_resample_b;
        float resample_khz = c == 0 ? app->settings.resample_rate_a : app->settings.resample_rate_b;
        uint64_t hz = resample ? (uint64_t)llroundf(resample_khz * 1000.0f)
                               : (uint64_t)atomic_load(&app->sample_rate);
        gui_record_gdh_note_rf(c, c == 0 ? app->settings.rf_bits_a : app->settings.rf_bits_b, hz);
    }
    gui_record_gdh_flush_start_logs(app);
    (void)gui_record_gdh_write_sidecar(false, NULL);
    gui_capture_meta_mark_used();
}

/* gui_record_stop, on the caller's thread. The caption child makes the
 * caption timestamps, so asking it to quit here ends the captions with the RF. */
static void gui_record_gdh_stop_requested(void) {
    s_gdh.stop_mono_s = gui_record_gdh_mono_seconds();
    gui_record_gdh_utc_iso8601(s_gdh.ended_at, sizeof(s_gdh.ended_at));
    if (s_gdh.cc_started) gui_cc_record_request_stop();
}

/* Finalize thread, after the RF writers join and before the FLAC finish: the
 * video finish can block for seconds flushing an FFV1 GOP. */
static void gui_record_gdh_finish_children(gui_app_t *app) {
    bool video_lost = false;   /* the dongle stopped delivering a picture */
    if (s_gdh.video_started) {
        gui_video_record_finish();
        gui_video_record_status_t vs = gui_video_record_get_status();
        gui_preview_hold_release();
        s_gdh.video_started = false;
        gui_record_log_writef(vs.error ? "ERROR" : "INFO",
                 "Reference video: frames=%llu written=%llu dropped=%llu duped=%llu "
                 "skipped=%llu source %+.0f ppm bytes=%llu; audio %s",
                 (unsigned long long)vs.frames_submitted,
                 (unsigned long long)vs.frames_written,
                 (unsigned long long)vs.frames_dropped,
                 (unsigned long long)vs.frames_duped,
                 (unsigned long long)vs.frames_skipped,
                 vs.source_rate_ppm,
                 (unsigned long long)vs.output_bytes,
                 vs.audio_active ? vs.audio_device : (vs.audio_note[0] ? vs.audio_note : "off"));
        if (vs.error) {
            gui_app_count_system_errors(app, 1);
            if (vs.err_text[0]) gui_record_log_writef("ERROR", "Reference video error: %s", vs.err_text);
        }
        /* An encoder that ran happily on no input is not a good reference
         * video. frames_written follows the timeline, repeats included. */
        double recorded_s = s_gdh.stop_mono_s > 0.0 ? s_gdh.stop_mono_s - s_gdh.start_mono_s : 0.0;
        double covered_s = s_gdh.video_fps > 0.0 ? (double)vs.frames_written / s_gdh.video_fps : 0.0;
        if (vs.frames_submitted == 0) {
            video_lost = true;
            gui_record_log_writef("ERROR", "%s",
                "Reference video is empty: the dongle delivered no video during this recording");
        } else if (!vs.error && s_gdh.video_fps > 0.0 && recorded_s - covered_s > GDH_VIDEO_SHORT_S) {
            video_lost = true;
            gui_record_log_writef("ERROR",
                "Reference video is short: it covers %.1f s of a %.1f s recording "
                "(the dongle stopped delivering video)", covered_s, recorded_s);
        }
        if (video_lost && !vs.error) gui_app_count_system_errors(app, 1);
    }
    if (s_gdh.cc_started) {
        gui_cc_record_finish();
        gui_dongle_hold_close(&s_cc_hold);
        gui_cc_record_status_t cs = gui_cc_record_get_status();
        s_gdh.cc_started = false;
        gui_record_log_writef(cs.error ? "ERROR" : "INFO",
                 "Closed captions: device=%s lines=%u bytes=%llu spawn_offset=%.2fs",
                 cs.device, cs.caption_lines,
                 (unsigned long long)cs.output_bytes, cs.start_offset_s);
        if (cs.error && cs.err_text[0]) {
            gui_record_log_writef("ERROR", "Closed-caption error: %s", cs.err_text);
            gui_app_count_system_errors(app, 1);
        } else if (!cs.captions_seen && video_lost) {
            gui_record_log_writef("WARN", "%s",
                "Closed captions: none were recorded, but the dongle's video also stopped, "
                "so this says nothing about whether the tape has captions.");
        } else if (!cs.captions_seen) {
            /* A tape with no captions leaves a header-only file, which looks
             * like an ffmpeg too old to emit a full cc_data byte; name both. */
            gui_record_log_writef("INFO", "%s",
                "Closed captions: none were present on this tape (this is not a fault). "
                "If you expected some, run --cc-probe --live to check the decoder.");
        }
    }
}

/* Finalize thread, after the verdict and before the log closes. */
static void gui_record_gdh_finished(const gui_record_gdh_end_t *end) {
    if (gui_record_gdh_write_sidecar(true, end)) {
        gui_record_log_writef("INFO", "Capture metadata sidecar complete: %s",
                              gui_capture_sidecar_basename(s_gdh.sidecar_path));
    }
}

/* Net server: upstream's capture source-loss counter (gui_record.c), read so
 * a capture end can be reported to legacy clients as lost or clean. */
uint64_t gui_record_source_loss_count(void) {
    return (uint64_t)atomic_load(&s_capture_source_loss_count);
}


/* ---- headless modes and selftests (ported from the fork's record path) ---- */
/* Harnesses that compile gui_record.c on its own define
 * GUI_RECORD_GDH_NO_HEADLESS: these need the whole app (capture, preview). */
#ifndef GUI_RECORD_GDH_NO_HEADLESS

/* Round-trips the reference-video settings through the on-disk file. Runs
 * against a scratch file unless --config already points the settings at one:
 * this used to rewrite the real settings file with its probe values. */
int gui_record_video_settings_test_main(void)
{
    static char scratch_path[512];
    if (!gui_settings_override_active()) {
#if defined(_WIN32) || defined(_WIN64)
        const char *tmp = getenv("TEMP");
        if (!tmp || !tmp[0]) tmp = ".";
        snprintf(scratch_path, sizeof(scratch_path), "%s\\misrc_video_settings_test.json", tmp);
#else
        const char *tmp = getenv("TMPDIR");
        if (!tmp || !tmp[0]) tmp = "/tmp";
        snprintf(scratch_path, sizeof(scratch_path), "%s/misrc_video_settings_test.json", tmp);
#endif
        remove(scratch_path);
        gui_settings_set_override_path(scratch_path);
        printf("settings file: %s (scratch)\n", scratch_path);
    }

    gui_settings_t a;
    memset(&a, 0, sizeof(a));
    gui_settings_load(&a);

    /* Values chosen to be different from every default, so a field that is
     * silently not persisted shows up as a mismatch rather than a coincidence. */
    a.video_record_enabled = true;
    a.usbref_codec = 1;                       /* FFV1 */
    snprintf(a.video_output_tag, sizeof(a.video_output_tag), "refcam");
    snprintf(a.ffmpeg_path, sizeof(a.ffmpeg_path), "/opt/custom/ffmpeg");
    a.usbref_h264_chroma = 422;
    a.usbref_ffv1_chroma = 420;
    a.usbref_h264_crf = 23;
    snprintf(a.usbref_h264_preset, sizeof(a.usbref_h264_preset), "fast");
    a.usbref_h264_keyint = 50;
    a.usbref_interlace = VIDEO_INTERLACE_OFF;
    gui_settings_save(&a);

    gui_settings_t b;
    memset(&b, 0, sizeof(b));
    gui_settings_load(&b);

    int rc = 0;
    printf("round-trip:\n");
    printf("  video_record_enabled : %d -> %d\n", a.video_record_enabled, b.video_record_enabled);
    printf("  usbref_codec   : %d -> %d\n", a.usbref_codec, b.usbref_codec);
    printf("  video_output_tag     : %s -> %s\n", a.video_output_tag, b.video_output_tag);
    printf("  ffmpeg_path          : %s -> %s\n", a.ffmpeg_path, b.ffmpeg_path);
    printf("  video_filename       : %s\n", b.video_filename);
    printf("  encode               : h264 %d ffv1 %d crf %d %s keyint %d interlace %d -> "
           "h264 %d ffv1 %d crf %d %s keyint %d interlace %d\n",
           a.usbref_h264_chroma, a.usbref_ffv1_chroma, a.usbref_h264_crf, a.usbref_h264_preset,
           a.usbref_h264_keyint, a.usbref_interlace,
           b.usbref_h264_chroma, b.usbref_ffv1_chroma, b.usbref_h264_crf, b.usbref_h264_preset,
           b.usbref_h264_keyint, b.usbref_interlace);
    if (a.usbref_h264_chroma != b.usbref_h264_chroma || a.usbref_ffv1_chroma != b.usbref_ffv1_chroma ||
        a.usbref_h264_crf != b.usbref_h264_crf || strcmp(a.usbref_h264_preset, b.usbref_h264_preset) ||
        a.usbref_h264_keyint != b.usbref_h264_keyint || a.usbref_interlace != b.usbref_interlace) {
        printf("FAIL: encode options did not round-trip\n"); rc = 1;
    }

    if (a.video_record_enabled != b.video_record_enabled) { printf("FAIL: enabled\n"); rc = 1; }
    if (a.usbref_codec != b.usbref_codec)     { printf("FAIL: codec\n"); rc = 1; }
    if (strcmp(a.video_output_tag, b.video_output_tag))   { printf("FAIL: tag\n"); rc = 1; }
    if (strcmp(a.ffmpeg_path, b.ffmpeg_path))             { printf("FAIL: ffmpeg_path\n"); rc = 1; }
    /* The load path re-runs the namer, so the tag must have reached the name. */
    if (b.video_filename[0] && !strstr(b.video_filename, "refcam")) {
        printf("FAIL: tag did not reach the generated filename\n"); rc = 1;
    }

    /* A hand-edited file must not be able to select a codec that does not
     * exist -- the loader clamps rather than trusting the number. */
    gui_settings_t c = b;
    c.usbref_codec = 99;
    /* The same for every encode option: clamped or reset, never trusted. */
    c.usbref_h264_chroma = 444;
    c.usbref_ffv1_chroma = 0;
    c.usbref_h264_crf = 99;
    snprintf(c.usbref_h264_preset, sizeof(c.usbref_h264_preset), "placebo");
    c.usbref_h264_keyint = 0;
    c.usbref_interlace = 7;
    gui_settings_save(&c);
    gui_settings_t d;
    memset(&d, 0, sizeof(d));
    gui_settings_load(&d);
    printf("  out-of-range codec 99 -> %d (must be 0 or 1)\n", d.usbref_codec);
    if (d.usbref_codec != 0 && d.usbref_codec != 1) {
        printf("FAIL: codec not clamped\n"); rc = 1;
    }
    printf("  out-of-range encode -> h264 %d ffv1 %d crf %d %s keyint %d interlace %d "
           "(must be 420 422 51 veryfast 1 0)\n",
           d.usbref_h264_chroma, d.usbref_ffv1_chroma, d.usbref_h264_crf, d.usbref_h264_preset,
           d.usbref_h264_keyint, d.usbref_interlace);
    if (d.usbref_h264_chroma != 420 || d.usbref_ffv1_chroma != 422 || d.usbref_h264_crf != 51 ||
        strcmp(d.usbref_h264_preset, "veryfast") || d.usbref_h264_keyint != 1 || d.usbref_interlace != 0) {
        printf("FAIL: encode options not clamped\n"); rc = 1;
    }

    printf("%s\n", rc ? "SETTINGS TEST FAILED" : "settings test passed");
    if (scratch_path[0]) remove(scratch_path);
    return rc;
}

int gui_record_cc_settings_test_main(void)
{
    /* Same scratch discipline as the video test above, and for the same
     * reason: without --config, gui_settings_load/save hit the LIVE settings
     * file, which on a capture host belongs to a running GUI. This mode
     * writing probe values into it would be a real fault, not a test detail. */
    static char scratch_path[512];
    if (!gui_settings_override_active()) {
#if defined(_WIN32) || defined(_WIN64)
        const char *tmp = getenv("TEMP");
        if (!tmp || !tmp[0]) tmp = ".";
        snprintf(scratch_path, sizeof(scratch_path), "%s\\misrc_cc_settings_test.json", tmp);
#else
        const char *tmp = getenv("TMPDIR");
        if (!tmp || !tmp[0]) tmp = "/tmp";
        snprintf(scratch_path, sizeof(scratch_path), "%s/misrc_cc_settings_test.json", tmp);
#endif
        remove(scratch_path);
        gui_settings_set_override_path(scratch_path);
        printf("settings file: %s (scratch)\n", scratch_path);
    }

    gui_settings_t a;
    memset(&a, 0, sizeof(a));
    gui_settings_load(&a);

    /* Deliberately unlike every default, so a field that is silently not
     * persisted shows up as a mismatch rather than a coincidence. The tag
     * carries characters a filename must not, to prove sanitising happens. */
    a.usbref_cc_enabled = true;
    snprintf(a.usbref_cc_tag, sizeof(a.usbref_cc_tag), "cc test/2");
    snprintf(a.usbref_cc_vbi_device, sizeof(a.usbref_cc_vbi_device), "/dev/vbi7");
    a.auto_names_enabled = true;
    snprintf(a.output_base_name, sizeof(a.output_base_name), "TESTTAPE");
    gui_settings_save(&a);

    gui_settings_t b;
    memset(&b, 0, sizeof(b));
    gui_settings_load(&b);

    int rc = 0;
    printf("round-trip:\n");
    printf("  usbref_cc_enabled : %d -> %d\n", a.usbref_cc_enabled, b.usbref_cc_enabled);
    printf("  usbref_cc_tag     : %s -> %s\n", a.usbref_cc_tag, b.usbref_cc_tag);
    printf("  usbref_cc_vbi_device     : %s -> %s\n", a.usbref_cc_vbi_device, b.usbref_cc_vbi_device);
    printf("  usbref_cc_filename       : %s\n", b.usbref_cc_filename);

    if (a.usbref_cc_enabled != b.usbref_cc_enabled) { printf("FAIL: enabled\n"); rc = 1; }
    if (strcmp(a.usbref_cc_tag, b.usbref_cc_tag))   { printf("FAIL: tag\n"); rc = 1; }
    if (strcmp(a.usbref_cc_vbi_device, b.usbref_cc_vbi_device))   { printf("FAIL: vbi device\n"); rc = 1; }

    /* The load path re-runs the namer, so the tag must have reached the name,
     * sanitised, and the extension must still be the one the muxer writes. */
    if (!strstr(b.usbref_cc_filename, "cc-test")) {
        printf("FAIL: sanitised tag did not reach the generated filename\n"); rc = 1;
    }
    if (strstr(b.usbref_cc_filename, "/")) {
        printf("FAIL: the tag's path separator survived into the filename\n"); rc = 1;
    }
    size_t n = strlen(b.usbref_cc_filename);
    if (n < 4 || strcmp(b.usbref_cc_filename + n - 4, ".scc") != 0) {
        printf("FAIL: generated caption filename does not end in .scc\n"); rc = 1;
    }

    /* An empty device means "derive it from the preview device", and must
     * survive as empty rather than being helpfully filled in on save. */
    gui_settings_t c = b;
    c.usbref_cc_vbi_device[0] = '\0';
    gui_settings_save(&c);
    gui_settings_t d;
    memset(&d, 0, sizeof(d));
    gui_settings_load(&d);
    printf("  empty usbref_cc_vbi_device -> '%s' (must stay empty = auto)\n", d.usbref_cc_vbi_device);
    if (d.usbref_cc_vbi_device[0]) { printf("FAIL: empty device did not survive\n"); rc = 1; }

    printf("%s\n", rc ? "CC SETTINGS TEST FAILED" : "cc settings test passed");
    if (scratch_path[0]) remove(scratch_path);
    return rc;
}

/* One headless recording from the simulated device straight to files, with
 * no window and no clicking: --headless-record and --capture-meta-selftest. The
 * settings are built from defaults (never loaded), so two runs are directly
 * comparable; the caller decides which settings file a save would reach. */
typedef struct {
    const char *out_dir;
    int seconds;
    bool with_video;
    bool use_flac;
    bool with_cc;
    const char *base_name;     /* NULL = "auto" */
    uint32_t memory_budget_gb; /* 0 = the default budget */
    int finalize_wait_s;       /* 0 = 30 s */
    bool mark_source_loss;     /* selftest: report input loss 1 s in */
} gui_record_headless_opts_t;

static int gui_record_headless_run(const gui_record_headless_opts_t *o,
                                   char *rf_a, size_t rf_a_cap, char *rf_b, size_t rf_b_cap)
{
    static gui_app_t app;
    memset(&app, 0, sizeof(app));
    gui_settings_init_defaults(&app.settings);

    snprintf(app.settings.output_path, sizeof(app.settings.output_path), "%s", o->out_dir);
    snprintf(app.settings.output_base_name, sizeof(app.settings.output_base_name), "%s",
             o->base_name ? o->base_name : "auto");
    app.settings.auto_names_enabled = true;
    /* Deterministic filenames, so the two runs are directly comparable. */
    app.settings.append_timestamp_on_capture_start = false;
    app.settings.use_flac = o->use_flac;
    app.settings.capture_a = true;
    app.settings.capture_b = true;
    app.settings.video_record_enabled = o->with_video;
    app.settings.usbref_cc_enabled = o->with_cc;
    app.settings.enable_audio_4ch = false;
    app.settings.enable_audio_2ch_12 = false;
    app.settings.enable_audio_2ch_34 = false;
    if (o->memory_budget_gb) app.settings.memory_budget_gb = o->memory_budget_gb;
    gui_settings_refresh_auto_names(&app.settings);

    gui_app_init(&app);
    /* main() does this for the real app; without it the preview singleton is
     * all zeros and reports UNSUPPORTED. */
    gui_preview_init(NULL);
    if (o->with_video) gui_preview_refresh_devices();
    gui_app_enumerate_devices(&app);

    int sim = -1;
    for (int i = 0; i < app.device_count; i++) {
        if (app.devices[i].type == DEVICE_TYPE_SIMULATED) { sim = i; break; }
    }
    if (sim < 0) { fprintf(stderr, "no simulated device\n"); return 2; }
    app.selected_device = sim;

    /* Returns 0 on success, not a bool. */
    int cap_rc = gui_app_start_capture(&app);
    if (cap_rc != 0) {
        fprintf(stderr, "start_capture failed (%d): %s\n", cap_rc, app.status_message);
        return 2;
    }
    struct timespec settle = { 1, 0 };
    nanosleep(&settle, NULL);

    int rs = gui_record_start(&app);
    if (rs != RECORD_OK) {
        fprintf(stderr, "record_start returned %d: %s\n", rs, app.status_message);
        gui_app_stop_capture(&app);
        return 2;
    }
    printf("recording %ds (video=%s, %s) -> %s\n", o->seconds, o->with_video ? "on" : "off",
           o->use_flac ? "flac" : "raw", o->out_dir);

    for (int i = 0; i < o->seconds; i++) {
        struct timespec ts = { 1, 0 };
        nanosleep(&ts, NULL);
        if (i == 0 && o->mark_source_loss) gui_record_mark_source_loss();
    }

    gui_app_stop_recording(&app);
    /* Finalize runs on its own thread; wait it out rather than racing it, and
     * reap it (the thread stays "running" until joined, so polling
     * gui_record_is_finalizing() alone always waited the full 30 s). */
    int finalize_polls = (o->finalize_wait_s > 0 ? o->finalize_wait_s : 30) * 10;
    for (int i = 0; i < finalize_polls && gui_record_is_finalizing(); i++) {
        if (gui_record_collect_finalize_if_done()) break;
        struct timespec ts = { 0, 100 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
    gui_app_stop_capture(&app);

    if (o->with_video) {
        gui_video_record_status_t vs = gui_video_record_get_status();
        printf("video: submitted=%llu written=%llu dropped=%llu bytes=%llu%s%s\n",
               (unsigned long long)vs.frames_submitted,
               (unsigned long long)vs.frames_written,
               (unsigned long long)vs.frames_dropped,
               (unsigned long long)vs.output_bytes,
               vs.error ? " err=" : "", vs.error ? vs.err_text : "");
    }
    if (rf_a && rf_a_cap) snprintf(rf_a, rf_a_cap, "%s", app.settings.output_filename_a);
    if (rf_b && rf_b_cap) snprintf(rf_b, rf_b_cap, "%s", app.settings.output_filename_b);
    return 0;
}

/* Headless record: captures from the simulated device straight to files, with
 * no window and no clicking. Exists for one comparison in particular -- the RF
 * outputs from a run with the reference video ON must be byte-identical to a
 * run with it OFF. That is the proof that the video path cannot perturb the
 * capture it sits beside. */
int gui_record_auto_record_main(const char *out_dir, int seconds, bool with_video,
                                bool use_flac, bool with_cc)
{
    gui_record_headless_opts_t o = { out_dir, seconds, with_video, use_flac, with_cc, NULL, 0, 0, false };
    char rf_a[MAX_FILENAME_LEN], rf_b[MAX_FILENAME_LEN];
    int rc = gui_record_headless_run(&o, rf_a, sizeof(rf_a), rf_b, sizeof(rf_b));
    if (rc != 0) return rc;
    printf("rfA=%s rfB=%s\n", rf_a, rf_b);
    if (gui_record_last_stop_failed()) {
        printf("recording incomplete (see the capture log's verdict line)\n");
        return 1;
    }
    return 0;
}

/* ---- --record-gate-selftest ---------------------------------------------- */

/* No device, no files: a finalize is marked in flight and gui_record_start
 * must refuse with the finalize status, in both phases of a finalize (the
 * thread still running, and done but not yet joined); once it is collected
 * the same call must get past the gate, and reaches "Start capture first". */
int gui_record_finalize_gate_selftest_main(void)
{
    static gui_app_t app;
    memset(&app, 0, sizeof(app));
    gui_settings_init_defaults(&app.settings);
    int failures = 0;
    const char *want = "Finalizing previous recording";

    struct { const char *phase; bool finalizing; bool thread_running; } held[] = {
        { "finalize thread running", true, true },
        { "finalize done, thread not yet joined", false, true },
    };
    for (size_t i = 0; i < sizeof(held) / sizeof(held[0]); i++) {
        atomic_store(&s_record_stop_finalize_done, false);
        atomic_store(&s_record_stop_finalizing, held[i].finalizing);
        atomic_store(&s_finalize_thread_running, held[i].thread_running);
        app.is_capturing = true;
        app.status_message[0] = '\0';
        int rc = gui_record_start(&app);
        bool ok = rc == RECORD_ERROR && strstr(app.status_message, want) != NULL && !app.is_recording;
        printf("%s: %s -> rc=%d status=\"%s\"\n", ok ? "PASS" : "FAIL", held[i].phase, rc,
               app.status_message);
        if (!ok) failures++;
    }

    atomic_store(&s_record_stop_finalizing, false);
    atomic_store(&s_finalize_thread_running, false);
    atomic_store(&s_record_stop_finalize_done, false);
    app.is_capturing = false;
    app.status_message[0] = '\0';
    int rc = gui_record_start(&app);
    bool past = rc == RECORD_ERROR && strstr(app.status_message, "Start capture first") != NULL;
    printf("%s: no finalize -> past the gate (rc=%d status=\"%s\")\n", past ? "PASS" : "FAIL", rc,
           app.status_message);
    if (!past) failures++;

    printf("%s\n", failures ? "record gate selftest FAILED" : "record gate selftest passed");
    return failures ? 1 : 0;
}

/* ---- --capture-meta-selftest --------------------------------------------- */

#if defined(_WIN32) || defined(_WIN64)
#include <direct.h>
#include <process.h>
#define cm_getpid _getpid
#define cm_rmdir_os _rmdir
#else
#define cm_getpid getpid
#define cm_rmdir_os rmdir
#endif

static int s_cm_failures = 0;

#define CM_CHECK(cond, ...) do { \
        if (!(cond)) { printf("FAIL: "); printf(__VA_ARGS__); printf("\n"); s_cm_failures++; } \
    } while (0)

static int cm_mkdir(const char *path)
{
#if defined(_WIN32) || defined(_WIN64)
    return _mkdir(path);
#else
    return mkdir(path, 0755);
#endif
}

/* The one file in dir whose name ends in suffix, as a full path. */
static bool cm_find(const char *dir, const char *suffix, char *out, size_t cap)
{
    DIR *d = opendir(dir);
    if (!d) return false;
    bool found = false;
    size_t sl = strlen(suffix);
    struct dirent *e;
    while ((e = readdir(d)) != NULL) {
        size_t nl = strlen(e->d_name);
        if (nl > sl && strcmp(e->d_name + nl - sl, suffix) == 0) {
            snprintf(out, cap, "%s/%s", dir, e->d_name);
            found = true;
            break;
        }
    }
    closedir(d);
    return found;
}

static char *cm_read(const char *path)
{
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    char *buf = malloc(1 << 20);
    if (!buf) { fclose(f); return NULL; }
    size_t n = fread(buf, 1, (1 << 20) - 1, f);
    fclose(f);
    buf[n] = '\0';
    return buf;
}

/* Remove every regular file in dir, then dir. */
static void cm_rmdir(const char *dir)
{
    DIR *d = opendir(dir);
    if (d) {
        struct dirent *e;
        while ((e = readdir(d)) != NULL) {
            if (strcmp(e->d_name, ".") == 0 || strcmp(e->d_name, "..") == 0) continue;
            char p[1024];
            snprintf(p, sizeof(p), "%s/%s", dir, e->d_name);
            remove(p);
        }
        closedir(d);
    }
    cm_rmdir_os(dir);
}

#if LIBFLAC_ENABLED == 1
static bool cm_flac_has_tag(const char *path, const char *entry)
{
    FLAC__StreamMetadata *tags = NULL;
    if (!FLAC__metadata_get_tags(path, &tags) || !tags) return false;
    bool found = false;
    size_t len = strlen(entry);
    for (uint32_t i = 0; i < tags->data.vorbis_comment.num_comments; i++) {
        const FLAC__StreamMetadata_VorbisComment_Entry *c = &tags->data.vorbis_comment.comments[i];
        if (c->length == len && memcmp(c->entry, entry, len) == 0) { found = true; break; }
    }
    FLAC__metadata_object_delete(tags);
    return found;
}
#endif

/* Checks common to both runs: the sidecar sits next to the log with the same
 * stem, is complete, and names the RF files that really exist. */
static char *cm_check_run(const char *label, const char *dir, const char *rf_a, const char *rf_b,
                          char *log_text_out[1], char *sidecar_path, size_t sidecar_cap)
{
    char log_path[1024];
    *log_text_out = NULL;
    bool have_sidecar = cm_find(dir, GUI_CAPTURE_SIDECAR_SUFFIX, sidecar_path, sidecar_cap);
    bool have_log = cm_find(dir, "_misrc_capture.log", log_path, sizeof(log_path));
    CM_CHECK(have_sidecar, "%s: no *%s in %s", label, GUI_CAPTURE_SIDECAR_SUFFIX, dir);
    CM_CHECK(have_log, "%s: no *_misrc_capture.log in %s", label, dir);
    if (!have_sidecar || !have_log) return NULL;
    size_t stem_s = strlen(sidecar_path) - strlen(GUI_CAPTURE_SIDECAR_SUFFIX);
    size_t stem_l = strlen(log_path) - strlen("_misrc_capture.log");
    CM_CHECK(stem_s == stem_l && strncmp(sidecar_path, log_path, stem_s) == 0,
             "%s: the sidecar and the log do not share a stem (%s vs %s)", label, sidecar_path, log_path);
    char tmp_probe[1100];
    snprintf(tmp_probe, sizeof(tmp_probe), "%s.tmp.%d", sidecar_path, (int)cm_getpid());
    struct stat st;
    CM_CHECK(stat(tmp_probe, &st) != 0, "%s: a sidecar temp file was left behind", label);

    char *side = cm_read(sidecar_path);
    *log_text_out = cm_read(log_path);
    CM_CHECK(side != NULL && *log_text_out != NULL, "%s: cannot read the sidecar or the log", label);
    if (!side) return NULL;
    CM_CHECK(strstr(side, "\"schema\": \"misrc-gui.capture-meta/1\"") != NULL, "%s: sidecar schema", label);
    CM_CHECK(strstr(side, "\"state\": \"complete\"") != NULL, "%s: sidecar state is not complete", label);
    CM_CHECK(strstr(side, "\"ended_at\": null") == NULL, "%s: complete sidecar has no ended_at", label);
    CM_CHECK(strstr(side, "\"result\": {\"drops\": ") != NULL, "%s: complete sidecar has no result", label);
    const char *names[2] = { rf_a, rf_b };
    const char *keys[2] = { "rf_a", "rf_b" };
    for (int c = 0; c < 2; c++) {
        char want[600];
        snprintf(want, sizeof(want), "\"%s\": {\"name\": \"%s\"", keys[c], names[c]);
        CM_CHECK(strstr(side, want) != NULL, "%s: sidecar %s.name is not %s", label, keys[c], names[c]);
        char full[1024];
        snprintf(full, sizeof(full), "%s/%s", dir, names[c]);
        CM_CHECK(stat(full, &st) == 0 && st.st_size > 0, "%s: %s does not exist", label, full);
        char bytes[96];
        snprintf(bytes, sizeof(bytes), "\"bytes\": %llu}", (unsigned long long)st.st_size);
        CM_CHECK(strstr(side, bytes) != NULL, "%s: sidecar %s.bytes is not the file size", label, keys[c]);
    }
    char want_log[700];
    snprintf(want_log, sizeof(want_log), "Capture metadata sidecar: %s",
             gui_capture_sidecar_basename(sidecar_path));
    CM_CHECK(*log_text_out && strstr(*log_text_out, want_log) != NULL, "%s: log does not name the sidecar", label);
    /* Both metadata sets, independent (v1.2.8 sync): upstream's saved Ingest
     * block and the fork's per-run Capture metadata block. */
    CM_CHECK(*log_text_out && strstr(*log_text_out, "Ingest metadata project: ") != NULL,
             "%s: the log has no Ingest metadata block", label);
    CM_CHECK(*log_text_out && strstr(*log_text_out, "Capture metadata linked: ") != NULL,
             "%s: the log has no Capture metadata block", label);
    CM_CHECK(strstr(side, "\"complete\": ") != NULL && strstr(side, "\"source_loss\": ") != NULL,
             "%s: the sidecar result has no verdict", label);
    CM_CHECK(*log_text_out && (strstr(*log_text_out, "Session complete") != NULL ||
                               strstr(*log_text_out, "Recording incomplete") != NULL),
             "%s: the log has no verdict line (Session complete / Recording incomplete)", label);
    /* A clean simulated run (no drops of any kind) must be complete. */
    if (strstr(side, "\"result\": {\"drops\": 0, ") != NULL &&
        strstr(side, "\"source_loss\": 0}") != NULL) {
        CM_CHECK(strstr(side, "\"complete\": true, \"source_loss\": 0}") != NULL,
                 "%s: a run with no drops is not complete", label);
        CM_CHECK(!gui_record_last_stop_failed(), "%s: gui_record_last_stop_failed() after a clean run", label);
    }
    return side;
}

int gui_record_capture_meta_selftest_main(const char *keep_dir, int linked_seconds)
{
    s_cm_failures = 0;
    if (linked_seconds <= 0) linked_seconds = 2;
    char root[700], dir_linked[760], dir_unlinked[760], dir_loss[760], cfg[760];
    if (keep_dir && keep_dir[0]) {
        snprintf(root, sizeof(root), "%s", keep_dir);
    } else {
#if defined(_WIN32) || defined(_WIN64)
        const char *tmp = getenv("TEMP");
        if (!tmp || !tmp[0]) tmp = ".";
#else
        const char *tmp = getenv("TMPDIR");
        if (!tmp || !tmp[0]) tmp = "/tmp";
#endif
        snprintf(root, sizeof(root), "%s/misrc_capture_meta_selftest_%d", tmp, (int)cm_getpid());
    }
    snprintf(dir_linked, sizeof(dir_linked), "%s/linked", root);
    snprintf(dir_unlinked, sizeof(dir_unlinked), "%s/unlinked", root);
    snprintf(dir_loss, sizeof(dir_loss), "%s/source_loss", root);
    snprintf(cfg, sizeof(cfg), "%s/settings.json", root);
    cm_mkdir(root);
    cm_mkdir(dir_linked);
    cm_mkdir(dir_unlinked);
    cm_mkdir(dir_loss);
    /* Never the live settings file: gui_app_init() saves when no override is
     * active, and on wm that file is the running server's. */
    gui_settings_set_override_path(cfg);
    printf("capture-meta selftest: %s%s\n", root, keep_dir ? " (kept)" : " (scratch)");

    /* 1. Linked, FLAC, A+B. Notes carry a line break, a quote and an e-acute. */
    gui_capture_meta_init();
    gui_capture_meta_t src;
    memset(&src, 0, sizeof(src));
    snprintf(src.asset_id, sizeof(src.asset_id), "st_asset_01");
    snprintf(src.client_id, sizeof(src.client_id), "st_client");
    snprintf(src.client_name, sizeof(src.client_name), "Selftest Family");
    snprintf(src.display_name, sizeof(src.display_name), "Selftest Tape");
    snprintf(src.index_text, sizeof(src.index_text), "4");
    snprintf(src.label, sizeof(src.label), "Tape 4");
    snprintf(src.format, sizeof(src.format), "VHS");
    snprintf(src.tape_speed, sizeof(src.tape_speed), "SP");
    snprintf(src.video_system, sizeof(src.video_system), "NTSC");
    src.hifi_audio_equipped = GUI_META_TRI_TRUE;
    src.black_and_white = GUI_META_TRI_FALSE;
    snprintf(src.notes, sizeof(src.notes), "line one\nsaid \"hi\" caf\xC3\xA9");
    snprintf(src.operator_name, sizeof(src.operator_name), "Selftest Operator");
    gui_capture_meta_set_linked(&src, "/selftest/session.json");
    /* The session asked for A only; the run records A and B (the operator
     * turned B back on). Both reach the log and the sidecar. */
    gui_capture_meta_set_rf_request(GUI_META_TRI_TRUE, GUI_META_TRI_FALSE);

    char rf_a[MAX_FILENAME_LEN], rf_b[MAX_FILENAME_LEN];
    gui_record_headless_opts_t lo = { dir_linked, linked_seconds, false, true, false, "Selftest_Linked", 0, 0, false };
    int rc = gui_record_headless_run(&lo, rf_a, sizeof(rf_a), rf_b, sizeof(rf_b));
    CM_CHECK(rc == 0, "linked run failed (%d)", rc);
    char sidecar[1024];
    char *log_text = NULL;
    char *side = rc == 0 ? cm_check_run("linked", dir_linked, rf_a, rf_b, &log_text, sidecar, sizeof(sidecar)) : NULL;
    if (side) {
        CM_CHECK(strstr(side, "\"linked\": true") != NULL, "linked: sidecar linked is not true");
        CM_CHECK(strstr(side, "\"asset_id\": \"st_asset_01\"") != NULL, "linked: sidecar asset_id");
        CM_CHECK(strstr(side, "\"client_id\": \"st_client\"") != NULL, "linked: sidecar client_id");
        CM_CHECK(strstr(side, "\"index\": 4,") != NULL, "linked: sidecar index");
        CM_CHECK(strstr(side, "\"hifi_audio_equipped\": true,") != NULL, "linked: sidecar hifi");
        CM_CHECK(strstr(side, "\"black_and_white\": false,") != NULL, "linked: sidecar b&w");
        CM_CHECK(strstr(side, "\"notes\": \"line one\\nsaid \\\"hi\\\" caf\xC3\xA9\"") != NULL,
                 "linked: sidecar notes are not JSON-escaped as expected");
        CM_CHECK(strstr(side, "\"operator\": \"Selftest Operator\"") != NULL &&
                 strstr(side, "\"operator_source\": \"session\"") != NULL, "linked: sidecar operator");
        CM_CHECK(strstr(side, "\"session_file\": \"/selftest/session.json\"") != NULL, "linked: session_file");
        CM_CHECK(strstr(side, "\"capture_format\": \"FLAC\"") != NULL, "linked: capture_format");
        CM_CHECK(strstr(side, "\"rf_channels\": {\"requested\": {\"a\": true, \"b\": false}, "
                              "\"recorded\": {\"a\": true, \"b\": true}},\n") != NULL,
                 "linked: sidecar rf_channels is not requested A-only / recorded A+B");
    }
    if (log_text) {
        CM_CHECK(strstr(log_text, "Capture metadata asset_id: st_asset_01\n") != NULL,
                 "linked: log has no 'Capture metadata asset_id: st_asset_01'");
        CM_CHECK(strstr(log_text, "Capture metadata notes: line one\\nsaid \"hi\" caf\xC3\xA9\n") != NULL,
                 "linked: log notes line is not escaped onto one line");
        CM_CHECK(strstr(log_text, "Capture metadata linked: true\n") != NULL, "linked: log linked");
        CM_CHECK(strstr(log_text, "Capture metadata hifi_audio_equipped: true\n") != NULL, "linked: log hifi");
        CM_CHECK(strstr(log_text, "Capture metadata operator_source: session\n") != NULL, "linked: log source");
        CM_CHECK(strstr(log_text, "Capture metadata rf_channels_requested: A=on B=off\n") != NULL,
                 "linked: log has no 'Capture metadata rf_channels_requested: A=on B=off'");
        CM_CHECK(strstr(log_text, "Capture metadata rf_channels_recorded: A=on B=on\n") != NULL,
                 "linked: log has no 'Capture metadata rf_channels_recorded: A=on B=on'");
    }
#if LIBFLAC_ENABLED == 1
    if (rc == 0) {
        char want_meta[700];
        snprintf(want_meta, sizeof(want_meta), "MISRC_CAPTURE_META=%s",
                 gui_capture_sidecar_basename(sidecar));
        const char *names[2] = { rf_a, rf_b };
        const char *chan[2] = { "MISRC_RF_CHANNEL=A", "MISRC_RF_CHANNEL=B" };
        for (int c = 0; c < 2; c++) {
            char full[1024];
            snprintf(full, sizeof(full), "%s/%s", dir_linked, names[c]);
            CM_CHECK(cm_flac_has_tag(full, "MISRC_ASSET_ID=st_asset_01"), "linked: %s has no MISRC_ASSET_ID", names[c]);
            CM_CHECK(cm_flac_has_tag(full, chan[c]), "linked: %s has no %s", names[c], chan[c]);
            CM_CHECK(cm_flac_has_tag(full, "MISRC_CLIENT_ID=st_client"), "linked: %s has no MISRC_CLIENT_ID", names[c]);
            CM_CHECK(cm_flac_has_tag(full, "MISRC_ASSET_LABEL=Tape 4"), "linked: %s has no MISRC_ASSET_LABEL", names[c]);
            CM_CHECK(cm_flac_has_tag(full, "MISRC_CAPTURE_LINKED=true"), "linked: %s has no MISRC_CAPTURE_LINKED", names[c]);
            CM_CHECK(cm_flac_has_tag(full, want_meta), "linked: %s has no %s", names[c], want_meta);
            CM_CHECK(cm_flac_has_tag(full, "RF_SAMPLE_RATE=40000000"), "linked: %s lost the finalize tags", names[c]);
        }
    }
#endif
    free(side);
    free(log_text);
    printf("  linked run: %s\n", s_cm_failures ? "FAILED" : "ok");

    /* 2. Unlinked, RAW: what nobody typed is "" / null, operator the OS login. */
    int before = s_cm_failures;
    gui_capture_meta_init();
    gui_record_headless_opts_t uo = { dir_unlinked, 1, false, false, false, "Selftest_Unlinked", 0, 0, false };
    rc = gui_record_headless_run(&uo, rf_a, sizeof(rf_a), rf_b, sizeof(rf_b));
    CM_CHECK(rc == 0, "unlinked run failed (%d)", rc);
    side = rc == 0 ? cm_check_run("unlinked", dir_unlinked, rf_a, rf_b, &log_text, sidecar, sizeof(sidecar)) : NULL;
    if (side) {
        CM_CHECK(strstr(side, "\"linked\": false") != NULL, "unlinked: sidecar linked is not false");
        CM_CHECK(strstr(side, "\"asset_id\": \"\"") != NULL, "unlinked: sidecar asset_id is not \"\"");
        CM_CHECK(strstr(side, "\"index\": null") != NULL, "unlinked: sidecar index is not null");
        CM_CHECK(strstr(side, "\"operator_source\": \"os_login\"") != NULL, "unlinked: operator_source");
        CM_CHECK(strstr(side, "\"session_file\": null") != NULL, "unlinked: session_file is not null");
        CM_CHECK(strstr(side, "\"capture_format\": \"RAW\"") != NULL, "unlinked: capture_format");
        CM_CHECK(strstr(side, "\"rf_channels\": {\"requested\": null, "
                              "\"recorded\": {\"a\": true, \"b\": true}},\n") != NULL,
                 "unlinked: sidecar rf_channels is not requested null / recorded A+B");
    }
    if (log_text) {
        CM_CHECK(strstr(log_text, "Capture metadata linked: false\n") != NULL, "unlinked: log linked");
        CM_CHECK(strstr(log_text, "Capture metadata asset_id: (empty)\n") != NULL, "unlinked: log asset_id");
        CM_CHECK(strstr(log_text, "Capture metadata index: (unset)\n") != NULL, "unlinked: log index");
        CM_CHECK(strstr(log_text, "Capture metadata rf_channels_") == NULL,
                 "unlinked: no session requested channels, but the log has rf_channels lines");
    }
    free(side);
    free(log_text);
    printf("  unlinked run: %s\n", s_cm_failures > before ? "FAILED" : "ok");

    /* 3. Input loss reported while recording (upstream's
     *    gui_record_mark_source_loss): the verdict is incomplete in the log,
     *    the sidecar and gui_record_last_stop_failed(). */
    before = s_cm_failures;
    gui_capture_meta_init();
    gui_record_headless_opts_t so = { dir_loss, 2, false, false, false, "Selftest_Loss", 0, 0, true };
    rc = gui_record_headless_run(&so, rf_a, sizeof(rf_a), rf_b, sizeof(rf_b));
    CM_CHECK(rc == 0, "source-loss run failed (%d)", rc);
    side = rc == 0 ? cm_check_run("source-loss", dir_loss, rf_a, rf_b, &log_text, sidecar, sizeof(sidecar)) : NULL;
    if (side) {
        CM_CHECK(strstr(side, "\"complete\": false, \"source_loss\": 1}") != NULL,
                 "source-loss: the sidecar result is not complete=false source_loss=1");
    }
    if (log_text) {
        CM_CHECK(strstr(log_text, "Recording incomplete") != NULL,
                 "source-loss: the log has no 'Recording incomplete' verdict");
    }
    CM_CHECK(gui_record_last_stop_failed(), "source-loss: gui_record_last_stop_failed() is false");
    /* A RAW run into a small tmpfs /tmp also trips the disk guard, whose note
     * the status line shows instead (upstream v1.3.1). */
    CM_CHECK(s_disk_guard_note[0] || strcmp(gui_record_stop_status(), "Recording incomplete") == 0,
             "source-loss: the stop status is \"%s\", not \"Recording incomplete\"", gui_record_stop_status());
    free(side);
    free(log_text);
    printf("  source-loss run: %s\n", s_cm_failures > before ? "FAILED" : "ok");

    /* 4. Exclusive create: an RF output that exists but is not covered by
     *    the confirmation (it appeared after the check) refuses the start and
     *    survives untouched. No capture needed: the check comes first. */
    before = s_cm_failures;
    {
        static gui_app_t xa;
        memset(&xa, 0, sizeof(xa));
        gui_settings_init_defaults(&xa.settings);
        snprintf(xa.settings.output_path, sizeof(xa.settings.output_path), "%s", dir_loss);
        snprintf(xa.settings.output_filename_a, sizeof(xa.settings.output_filename_a), "exclusive_a.flac");
        snprintf(xa.settings.output_filename_b, sizeof(xa.settings.output_filename_b), "exclusive_b.flac");
        xa.settings.capture_a = true;
        xa.settings.capture_b = true;
        xa.settings.enable_audio_4ch = false;
        xa.settings.enable_audio_2ch_12 = false;
        xa.settings.enable_audio_2ch_34 = false;
        for (int i = 0; i < 4; i++) xa.settings.enable_audio_1ch[i] = false;
        xa.settings.video_record_enabled = false;
        xa.settings.usbref_cc_enabled = false;
        char sentinel[1024];
        snprintf(sentinel, sizeof(sentinel), "%s/exclusive_a.flac", dir_loss);
        FILE *sf = fopen(sentinel, "wb");
        if (sf) { fputs("KEEP", sf); fclose(sf); }
        /* upstream's start checks capture readiness first, so test the
         * confirmation match itself: nothing confirmed, one output exists. */
        gui_record_output_targets_t none, now;
        memset(&none, 0, sizeof(none));
        bool xm = gui_record_match_output_targets(&xa, &none, &now);
        CM_CHECK(!xm && strstr(xa.status_message, "Recording outputs changed") != NULL,
                 "exclusive: an uncovered existing output was not refused (status=\"%s\")",
                 xa.status_message);
        char *kept = cm_read(sentinel);
        CM_CHECK(kept && strcmp(kept, "KEEP") == 0, "exclusive: the existing output was modified");
        free(kept);
        /* The overwrite prompt is cancelled by a capture handoff. */
        s_overwrite_pending = true;
        s_pending_app = &xa;
        s_pending_output_targets.existing_mask = 1u;
        gui_popup_confirm("Overwrite Files?", "selftest", "Overwrite", "Cancel", &s_overwrite_pending);
        gui_record_cancel_capture_confirmation(&xa);
        CM_CHECK(!gui_record_is_pending() && !gui_popup_is_open() && s_pending_app == NULL,
                 "cancel: the overwrite prompt survived gui_record_cancel_capture_confirmation");
    }
    printf("  exclusive create + prompt cancel: %s\n", s_cm_failures > before ? "FAILED" : "ok");

    gui_settings_set_override_path(NULL);
    remove(cfg);
    if (!keep_dir) {
        cm_rmdir(dir_linked);
        cm_rmdir(dir_unlinked);
        cm_rmdir(dir_loss);
        cm_rmdir(root);
    }
    if (s_cm_failures) {
        printf("CAPTURE-META SELFTEST FAILED (%d check(s))\n", s_cm_failures);
        return 1;
    }
    printf("capture-meta selftest passed\n");
    return 0;
}

int gui_record_name_test_main(void)
{
    static gui_app_t app;
    memset(&app, 0, sizeof(app));
    gui_settings_init_defaults(&app.settings);

    snprintf(app.settings.output_base_name, sizeof(app.settings.output_base_name), "tapetest");
    snprintf(app.settings.video_output_tag, sizeof(app.settings.video_output_tag), "ref cam");
    snprintf(app.settings.usbref_cc_tag, sizeof(app.settings.usbref_cc_tag), "cc one");
    snprintf(app.settings.rf_channel_tags[0], sizeof(app.settings.rf_channel_tags[0]), "luma");
    snprintf(app.settings.audio_output_tags[0], sizeof(app.settings.audio_output_tags[0]), "quad");
    app.settings.auto_names_enabled = true;
    app.settings.use_flac = true;
    app.settings.video_record_enabled = true;

    int rc = 0;

    /* Pass 1: timestamping off, so the two must be character-identical. */
    app.settings.append_timestamp_on_capture_start = false;
    gui_settings_refresh_auto_names(&app.settings);
    char s_video[MAX_FILENAME_LEN], s_a[MAX_FILENAME_LEN], s_4ch[MAX_FILENAME_LEN];
    char s_cc[MAX_FILENAME_LEN];
    snprintf(s_video, sizeof(s_video), "%s", app.settings.video_filename);
    snprintf(s_a, sizeof(s_a), "%s", app.settings.output_filename_a);
    snprintf(s_4ch, sizeof(s_4ch), "%s", app.settings.audio_4ch_filename);
    snprintf(s_cc, sizeof(s_cc), "%s", app.settings.usbref_cc_filename);

    gui_record_apply_auto_names(&app);
    printf("no timestamp:\n");
    printf("  settings namer video : %s\n", s_video);
    printf("  record   namer video : %s\n", app.settings.video_filename);
    printf("  settings namer rfA   : %s\n", s_a);
    printf("  record   namer rfA   : %s\n", app.settings.output_filename_a);
    printf("  settings namer 4ch   : %s\n", s_4ch);
    printf("  record   namer 4ch   : %s\n", app.settings.audio_4ch_filename);

    if (strcmp(s_video, app.settings.video_filename) != 0) {
        printf("FAIL: video names diverge with timestamping off\n"); rc = 1;
    }
    if (strcmp(s_a, app.settings.output_filename_a) != 0) {
        printf("FAIL: rfA names diverge with timestamping off\n"); rc = 1;
    }
    if (strcmp(s_4ch, app.settings.audio_4ch_filename) != 0) {
        printf("FAIL: 4ch names diverge with timestamping off\n"); rc = 1;
    }
    printf("  settings namer cc    : %s\n", s_cc);
    printf("  record   namer cc    : %s\n", app.settings.usbref_cc_filename);
    if (strcmp(s_cc, app.settings.usbref_cc_filename) != 0) {
        printf("FAIL: caption names diverge with timestamping off\n"); rc = 1;
    }
    if (strstr(s_cc, "cc-one") == NULL) {
        printf("FAIL: caption tag was not sanitised (%s)\n", s_cc); rc = 1;
    }

    /* Pass 2: timestamping on -- the record namer must differ, and only by
     * inserting the timestamp after the base name. */
    app.settings.append_timestamp_on_capture_start = true;
    gui_record_apply_auto_names(&app);
    printf("with timestamp:\n  record namer video : %s\n", app.settings.video_filename);

    if (strcmp(s_video, app.settings.video_filename) == 0) {
        printf("FAIL: timestamping had no effect on the video name\n"); rc = 1;
    } else if (strncmp(app.settings.video_filename, "tapetest_", 9) != 0 ||
               strstr(app.settings.video_filename, "_ref-cam_video.mkv") == NULL) {
        printf("FAIL: timestamped video name is not base + timestamp + tag + suffix\n"); rc = 1;
    }

    if (strcmp(s_cc, app.settings.usbref_cc_filename) == 0) {
        printf("FAIL: timestamping had no effect on the caption name\n"); rc = 1;
    } else if (strncmp(app.settings.usbref_cc_filename, "tapetest_", 9) != 0 ||
               strstr(app.settings.usbref_cc_filename, "_cc-one_captions.scc") == NULL) {
        printf("FAIL: timestamped caption name is not base + timestamp + tag + suffix\n"); rc = 1;
    }

    /* The tag contained a space; sanitize_tag must map it to '-' rather than
     * leave whitespace in a filename. */
    if (strstr(s_video, "ref-cam") == NULL) {
        printf("FAIL: tag was not sanitised (%s)\n", s_video); rc = 1;
    }

    /* Pass 3: RAW mode, timestamping off. The RAW extension is per-channel
     * and both namers must agree on it. No CXADC capture runs here, so no
     * channel is direct native: converted output, .s8 for 8-bit and .s16 for
     * 16-bit (.u8/.u16 only for a CXADC direct passthrough channel). */
    app.settings.append_timestamp_on_capture_start = false;
    app.settings.use_flac = false;
    app.settings.rf_bits_a = 8;
    app.settings.rf_bits_b = 16;
    gui_settings_refresh_auto_names(&app.settings);
    char s_raw_a[MAX_FILENAME_LEN], s_raw_b[MAX_FILENAME_LEN];
    snprintf(s_raw_a, sizeof(s_raw_a), "%s", app.settings.output_filename_a);
    snprintf(s_raw_b, sizeof(s_raw_b), "%s", app.settings.output_filename_b);
    gui_record_apply_auto_names(&app);
    printf("raw, no timestamp:\n");
    printf("  settings namer rfA   : %s\n", s_raw_a);
    printf("  record   namer rfA   : %s\n", app.settings.output_filename_a);
    printf("  settings namer rfB   : %s\n", s_raw_b);
    printf("  record   namer rfB   : %s\n", app.settings.output_filename_b);
    if (strcmp(s_raw_a, app.settings.output_filename_a) != 0 ||
        strcmp(s_raw_b, app.settings.output_filename_b) != 0) {
        printf("FAIL: RAW names diverge with timestamping off\n"); rc = 1;
    }
    size_t raw_a_len = strlen(s_raw_a), raw_b_len = strlen(s_raw_b);
    if (raw_a_len < 3 || strcmp(s_raw_a + raw_a_len - 3, ".s8") != 0) {
        printf("FAIL: 8-bit converted RAW name does not end in .s8 (%s)\n", s_raw_a); rc = 1;
    }
    if (raw_b_len < 4 || strcmp(s_raw_b + raw_b_len - 4, ".s16") != 0) {
        printf("FAIL: 16-bit converted RAW name does not end in .s16 (%s)\n", s_raw_b); rc = 1;
    }

    printf("%s\n", rc ? "NAME TEST FAILED" : "name test passed");
    return rc;
}

#endif /* GUI_RECORD_GDH_NO_HEADLESS */
