/*
 * MISRC GUI - Settings: the persisted struct and its descriptor table.
 *
 * Lives apart from gui_app.h so the settings code can be compiled without
 * raylib (the settings round-trip guard does exactly that).
 */
#ifndef GUI_SETTINGS_H
#define GUI_SETTINGS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "../../common/file_utils.h"   // FILE_PATH_MAX

#ifndef MAX_FILENAME_LEN
#define MAX_FILENAME_LEN 256
#endif

// GUI settings (bound to UI controls) - mirrors all CLI options
typedef struct {
    // Basic settings
    int device_index;
    char output_filename_a[MAX_FILENAME_LEN];
    char output_filename_b[MAX_FILENAME_LEN];
    char output_path[FILE_PATH_MAX];           // Default save path (Desktop)
    bool capture_a;
    bool capture_b;

    // Auto naming
    bool auto_names_enabled;                   // If true, derive filenames from output_base_name + parameters
    char output_base_name[MAX_FILENAME_LEN];   // Base name for outputs (no extension)

    // Timestamp behavior
    // If true, append a system-time timestamp captured at *record start* to the base name when generating output filenames.
    // This does not mutate output_base_name; it only affects derived filenames.
    bool append_timestamp_on_capture_start;

    // Capture duration limit (0 = no limit)
    uint32_t capture_limit_seconds;

    // Recording duration limit (0 = no limit)
    uint32_t record_limit_seconds;

    // RF bit depth selection (per-channel)
    // FLAC supports 8/12/16; RAW supports 8/16 (12 is disabled in RAW UI).
    int rf_preview_budget_percent;            // Shared preview budget: 50..300% of one logical core (machine-scaled default).
    uint8_t rf_bits_a;
    uint8_t rf_bits_b;
    // CXADC capture mode per card: false=8-bit @ base 40 MSPS,
    // true=driver tenbit (16-bit samples @ base 20 MSPS).
    // [0]=card A (cxadc0), [1]=card B (cxadc1).
    bool cxadc_tenbit_mode_card[2];
    // Optional per-channel RF tags used in auto naming (e.g. "luma", "chroma")
    char rf_channel_tags[2][32];

    // Capture control
    uint64_t sample_count;                     // Number of samples (0 = infinite)
    char capture_time[32];                     // Time string (e.g., "5:30" or "1:30:00")
    bool overwrite_files;                      // Overwrite without asking

    // Output files (used when auto_names_enabled=false, or as fallbacks)
    char aux_filename[MAX_FILENAME_LEN];
    char raw_filename[MAX_FILENAME_LEN];
    char audio_4ch_filename[MAX_FILENAME_LEN];
    char video_filename[MAX_FILENAME_LEN];   // reference video (MKV)
    char usbref_cc_filename[MAX_FILENAME_LEN];      // closed-caption sidecar (Scenarist SCC)
    char audio_2ch_12_filename[MAX_FILENAME_LEN];
    char audio_2ch_34_filename[MAX_FILENAME_LEN];
    char audio_1ch_filenames[4][MAX_FILENAME_LEN]; // Individual channel files

    // Processing options
    bool pad_lower_bits;                       // Pad lower 4 bits instead of upper
    bool show_peak_levels;                     // Display peak levels
    bool suppress_clip_a;                      // Suppress clipping messages A
    bool suppress_clip_b;                      // Suppress clipping messages B

    // Legacy flags (kept for backward-compatible settings load)
    bool reduce_8bit_a;                        // Reduce A to 8-bit
    bool reduce_8bit_b;                        // Reduce B to 8-bit

    // Resampling (if SOXR enabled)
    bool enable_resample_a;
    bool enable_resample_b;
    float resample_rate_a;                     // kHz
    float resample_rate_b;                     // kHz
    int resample_quality_a;                    // 0-4
    int resample_quality_b;                    // 0-4
    float resample_gain_a;                     // dB
    float resample_gain_b;                     // dB
#ifdef ENABLE_DDD
    uint8_t ddd_decimation;                    // Firmware 3.1 only: 1=40, 2=20 MSPS
#endif

    // FLAC compression
    bool use_flac;
    bool flac_12bit;                           // Legacy (kept for backward-compatible load)
    int flac_level;                            // 0-8
    bool flac_verification;                    // Verify encoder output
    int flac_threads;                          // Number of threads
    bool flac_affinity_enabled;                // Linux-only: pin FLAC work to selected CPU cores
    char flac_affinity_cpu_list[64];           // Linux/Windows affinity list, e.g. "10-17,20"

    // Audio output options
    bool enable_audio_4ch;
    // Reference video: the USB preview dongle's picture, encoded by ffmpeg
    // alongside the RF. The RF stays the archival master; this is for QC.
    bool video_record_enabled;
    int  usbref_codec;                 // 0 = H.264 (default), 1 = FFV1
    bool usbref_cc_enabled;                  // EIA-608 line-21 sidecar, off by default
    bool enable_audio_2ch_12;
    bool enable_audio_2ch_34;
    bool enable_audio_1ch[4];                  // Individual channel enables

    // Audio monitoring
    bool audio_monitor_playback;               // If true, play monitored audio to system output
    bool audio_monitor_ch34;                   // If true, monitor CH3/4; if false, monitor CH1/2
    bool misrc_mode;                           // If true, MISRC mode (default) with A/B channel swap
    bool misrc_v15_v25_ab_swap;               // If true, invert MISRC A/B mapping for V1.5/V2.5 hardware swap variants
    bool stop_on_dropout;                      // If true, automatically stop capture when stream dropout is detected

    // Level autostop: stop the recording when signal level stays below a
    // configurable threshold for a configurable duration (tape-end detection).
    // Independent from the digital dropout (frame error/missed frame) logic above.
    bool level_autostop_enabled;               // Enable/disable the level-based autostop
    // Level threshold as a normalized 0.X string (range 0.1-0.8). Historically
    // an integer percent string (e.g. "33"); a loaded value is migrated to 0.X
    // (hook_level_autostop_level in gui_settings_table.c).
    char level_autostop_level_str[16];         // Normalized level threshold (e.g. "0.4")
    char level_autostop_duration_str[16];      // Sustain duration as a seconds string (e.g. "30")
    // ADC full-scale peak-to-peak voltage for the level-autostop mV readout.
    // Device-specific (hsdaoh selectable 1/2 Vpp via hardware jumper, CXADC/DdD
    // 2 Vpp, FX3 1 Vpp). Re-defaulted to the backend default when the selected
    // device changes. level_autostop_vpp_hsdaoh remembers the hsdaoh hardware
    // 1/2 jumper setting across backend switches so switching away and back
    // restores the user's physical jumper value.
    float level_autostop_vpp;                  // Effective ADC full-scale Vpp (e.g. 2.0)
    float level_autostop_vpp_hsdaoh;           // hsdaoh hardware 1/2 Vpp jumper memory (1.0 or 2.0)

    // Per-channel audio labels (for auto naming, e.g. "linear", "baseband")
    char audio_1ch_labels[4][32];
    // Optional tags for non-mono audio outputs: [0]=4ch, [1]=stereo ch1/2, [2]=stereo ch3/4
    char audio_output_tags[3][32];
    char video_output_tag[32];
    char usbref_cc_tag[32];
    char ffmpeg_path[512];                   // empty = resolve automatically
    // RTSP stream: publishes the preview picture and the dongle's own audio so
    // a tape can be watched from another machine. Monitoring only -- the RF
    // stays the archival master and the MKV stays the QC artifact.
    // The USB preview device last connected, remembered so the app can open it
    // again at launch. Stored by path rather than index: /dev/videoN survives a
    // reboot, an enumeration order does not.
    char usbref_device_path[40];
    // The same device's USB port (V4L2 bus_info, e.g. "usb-0000:00:14.0-2").
    // The path above is NOT stable after all: /dev/videoN follows probe order,
    // and wm's two dongles swapped numbers across the F45 reboot (2026-11-17).
    // When set, launch matches on this and rewrites usbref_device_path to the
    // node the port has now; "" (a file saved before it existed) keeps the old
    // match-by-path. See gui_preview_find_saved().
    char usbref_device_bus[32];
    /* Analog capture settings for an SDTV dongle (em28xx and friends). Stored
     * by NAME rather than by index for the same reason the device is stored by
     * path: an index into a device-specific list means nothing once the device
     * changes, and the standard list differs between bridges.
     * Empty usbref_standard = auto-detect on connect. */
    char usbref_input[32];                  // "Composite", "S-Video"; empty = leave as-is
    char usbref_standard[24];               // "NTSC", "PAL"; empty = auto-detect
    /* The picture mode, as "YUYV:WxH@num/den". Previously the selected mode was
     * never persisted and every launch silently reverted to the largest one. */
    char usbref_mode_spec[40];
    int  usbref_aspect;                // 0 auto, 1 4:3, 2 16:9, 3 square pixels
    /* Preview-only crop, in source pixels off each edge. Deliberately NOT
     * applied to the recording: the reference MKV keeps the full active raster
     * so it stays frame-comparable with a tbc-video-export of the same tape. */
    int  usbref_crop_top;
    int  usbref_crop_bottom;
    int  usbref_crop_left;
    int  usbref_crop_right;
    /* Raw VBI node captions are read from. Empty means "derive it from
     * usbref_device_path by sysfs correlation" -- the VBI node on the same
     * dongle whose picture is being previewed. Not GS_CLIENT_LOCAL, for the
     * same reason usbref_device_path and usbref_rtsp_audio_device are not: in net
     * mode the server owns the capture hardware, and a client that could not
     * name the server's node could not configure captions at all. */
    char usbref_cc_vbi_device[64];
    bool usbref_rtsp_enabled;
    bool usbref_rtsp_lan;                    // false = loopback only (default)
    int  usbref_rtsp_port;                   // 0 = the built-in default (8654)
    int  usbref_rtsp_encoder;                // 0 auto, 1 NVENC, 2 software
    int  usbref_rtsp_bitrate_kbps;           // software encoder only; 0 = 2000
    bool usbref_rtsp_deinterlace;            // bwdif; costs latency, off by default
    // Set once the LAN warning has been read and accepted. Putting a tape on
    // the network is a deliberate act; after the first time, it is a toggle.
    bool usbref_rtsp_lan_acknowledged;              // false = ask before the first LAN switch
    // Require a password to WATCH. Off by default -- the stream is open unless
    // asked otherwise. The password itself is never stored: a fresh one is
    // drawn each time the stream starts and shown in the panel.
    bool usbref_rtsp_password;               // false = anyone who can reach it can watch
    char usbref_mediamtx_path[512];                 // empty = bundled copy, then PATH
    char usbref_rtsp_audio_device[96];              // empty = resolve from the video device;
                                                    // when set, the reference recording uses it too
    // Record the dongle's own audio (the camcorder's line out) as a FLAC
    // track in the reference video MKV. Capture-side: the dongle is on the
    // machine that records.
    bool usbref_audio_enabled;
    // How the reference MKV is encoded (USB Reference Video dialog, Recording
    // codec window); read when ffmpeg is spawned. Capture-side, like
    // usbref_codec. Defaults: H.264 4:2:0 CRF 18 veryfast keyframe 25, FFV1
    // 4:2:2, interlace auto (see output/gui_video_record.h).
    int  usbref_h264_chroma;                 // 420 or 422
    int  usbref_ffv1_chroma;                 // 420 or 422
    int  usbref_h264_crf;                    // 0-51
    char usbref_h264_preset[16];             // ultrafast .. medium
    int  usbref_h264_keyint;                 // 1-300 frames
    int  usbref_interlace;                   // 0 auto, 1 interlaced, 2 progressive
    // Upstream's Ingest metadata (Ingest window, saved, synced to M-Client
    // peers, written as the capture log's "Ingest metadata" block). Back on
    // the fork since the v1.2.8 sync (Reece, 2026-12-01): it is independent of
    // the per-run capture metadata in core/gui_capture_meta.h, which is never
    // saved.
    char ingest_project[128];
    char ingest_tape_id[128];
    char ingest_tape_format[128];
    char ingest_tape_size[128];
    char ingest_tape_speed[128];
    char ingest_tape_condition[128];
    char ingest_operator[128];
    char ingest_location[128];
    char ingest_notes[256];

    // Display settings (existing)
    bool show_grid;
    float time_scale;         // Time per division (ms)
    float amplitude_scale;    // Amplitude scale factor
    // The effective scale (desktop x ui_zoom_percent) snapped onto the 75-300
    // grid. Written for rollback only: builds before the desktop-relative zoom
    // read it as the whole scale. This build derives it and never reads it
    // back (gui_ui_apply_ui_scale).
    int ui_scale_percent;
    // "Follow desktop": while true the desktop's own scale (Xft.dpi, the
    // compositor, the Windows DPI) is the base the zoom multiplies, re-detected
    // as the window moves. Off, the desktop counts as 1x. Zooming leaves it on.
    bool ui_scale_auto;
    // Ctrl/Cmd+wheel, Ctrl/Cmd +/-/0 and the Settings stepper: 50-200% of the
    // desktop's size. 0 means the file predates the key (gui_settings_post_load
    // migrates it to 100% and turns Follow desktop on).
    int ui_zoom_percent;
    // Waveform amplitude scale mode (0=Basic majors-only, 1=Expanded thinned,
    // 2=Full all 0.1-0.8, 3=mV/1Vpp, 4=mV/2Vpp). Selected via a dropdown
    // on the waveform panel overlay beside the CH A/CH B label. Grid lines and
    // waveform stay put; only the tick labels (and tick density) change. The
    // mV modes also fix the ADC Vpp used by the level-autostop mV readout.
    int waveform_scale_mode;

    // Device discovery: V4L2/simple_capture device enumeration is opt-in.
    // Disabled by default since most users use hsdaoh/CXADC/DdD/FX3 backends;
    // enabling it lists OS video capture devices (e.g. MS2130 HDMI capture)
    // in the device dropdown.
    bool discover_simple_capture;
    // Advanced settings visibility: show/hide core-pinning controls in Settings.
    bool show_core_pinning_in_settings;

    // Max total capture/playback buffer RAM budget in GB (1-16). Applied at
    // buffer-manager init and re-applied on change when idle. Default 4 GB
    // mirrors the older code's ~4 GB target. Record A/B get the remainder
    // after fixed RF/Audio/Display allocations; record buffers stay lazy.
    uint32_t memory_budget_gb;

    // Where the record path spills what does not fit in the RAM record
    // buffers. Must be a LOCAL disk: the capture side writes it in real time.
    // Empty = automatic: the output folder when that is local, otherwise this
    // machine's cache folder (~/.cache/misrc_gui/spill and equivalents). A
    // network or RAM filesystem here is refused at record start.
    char record_spill_dir[FILE_PATH_MAX];

    // Update check metadata (GitHub releases). last_check_unix_s is persisted
    // so the automatic checker runs at most once every 7 days.
    uint64_t update_last_check_unix_s;
    char update_last_release_tag[64];
    bool update_available_cached;

    // RTL-SDR settings (only relevant when an RTL-SDR device is selected)
    uint64_t rtlsdr_freq_hz;              // Center frequency (Hz), default 100.0 MHz
    int     rtlsdr_gain_mode;             // 0 = auto, 1 = manual
    int     rtlsdr_gain_tenths_db;        // Manual gain in tenths of dB (0 = auto when auto mode)
    uint32_t rtlsdr_sample_rate_hz;       // Sample rate (Hz), default 2400000 (2.4 MSPS)
    bool    rtlsdr_agc;                   // RTL2832 AGC on/off
    bool    rtlsdr_offset_corr;           // RTL offset tuning correction on/off

    // Demod view settings (device-agnostic; apply to the Demod panel)
    int     demod_mode;                   // 0=WFM, 1=NFM, 2=AM, 3=USB, 4=LSB
    int     demod_bandwidth_hz;           // Approx target bandwidth (Hz), 0 = mode default
    float   demod_squelch;                // 0.0-1.0 squelch level (0 = open)
    float   demod_volume;                 // 0.0-2.0 output volume (1.0 = unity)
    int     demod_output_pair;            // 0 = CH1/2, 1 = CH3/4 (audio monitor output pair)

    // Video panel: the CVBS System selector's persisted pick
    // (0=PAL, 1=NTSC, 2=SECAM - gui_cvbs_set_format's value space).
    // Applied to every CVBS panel decoder at create; the System dropdown
    // writes the user's selection back here (saved with the normal
    // exit-time settings save). The generator Gen box writes 0-3 here
    // (3 = MESECAM, RF-only; composite maps it to SECAM).
    int     video_system;

    // Test Gen tape format family (0=VHS, 1=S-VHS, 2=Betamax, 3=Video8,
    // 4=Hi8 - gui_testgen_format_t). Drives the Channel B RF modulation
    // parameters; persisted so the generator reopens in the last pick.
    int     gen_tape_format;

    // Playback settings
    char playback_file_a[FILE_PATH_MAX];   // FLAC file for channel A playback
    char playback_file_b[FILE_PATH_MAX];   // FLAC file for channel B playback
    char playback_audio_file[FILE_PATH_MAX]; // Audio-rate file for the playback
                                             // monitor (drag-and-drop; the
                                             // position-synced feed in
                                             // gui_playback.c plays it via
                                             // Audio Mon)

    // Server/Client networking (cxadc_vhs_server-style peer mode).
    // net_mode: 0=Local (default, no networking), 1=Server (host/master),
    // 2=Client (connect to a host server, slave),
    // 3=old M-Server ID (loads as 1, the unified Server) and 4=M-Client
    // (upstream's Monitor & Remote client).
    int  net_mode;
    uint16_t net_server_port;                 // Port to listen on when Server.
    char net_server_port_str[16];             // Editable string mirror of net_server_port.
    char net_client_host[128];                // Host to connect to when Client.
    char net_client_port_str[16];             // Editable string mirror of net_client_port.
    uint16_t net_client_port;                 // Port to connect to when Client.
    /* M-Client ONLY: local output selection. Does not activate file transfer.
     * Never include this path in monitor HTTP commands or server settings. */
    char monitor_local_save_path[FILE_PATH_MAX];
    bool monitor_local_save_enabled;  /* M-Client only; never synced to M-Server */

    // Upstream v1.2.8 fields (rows appended in gui_settings_table.c).
    bool titlebar_app;                  // Windows: app-drawn title bar (true) or system dark caption
    bool ddd_use_winusb;                // Windows DdD v1 USB transport preference
    bool ddd_libusb_raw_io;             // Windows DdD v1 libusb RAW_IO preference
    // Hi-Fi decode on CH3/4 (processing/gui_hifi34.c). Source: 0 = Auto,
    // 1 = RF A, 2 = RF B. Format: 0 = Auto, 1 = VHS PAL, 2 = VHS NTSC,
    // 3 = Beta NTSC, 4 / 5 = 8mm PAL / NTSC. Decodes only when picked by hand (hifi34_enabled).
    int  hifi34_source;
    int  hifi34_format;
    bool hifi34_enabled;
    char popout_windows[192];           // Pop-out panels: "slot:open,x,y,w,h,fullscreen" ';'-joined
    int  level_autostop_channel;        // Autostop trigger channel: 0 = A, 1 = B
    int  rtlsdr_vga_index;              // Blog V4 manual VGA register index (0 to 8)
    bool rtlsdr_hifi_rf_record;         // Record mono real RF instead of native I/Q
    char rtlsdr_hifi_rf_tag[32];        // Optional mono RF filename label
    int  demod_region;                  // 0 Auto, 1 Europe/UK, 2 Americas, 3 Japan
    // Per-channel panel setup restored at launch, same syntax as --panel-view /
    // the Video decoder spec (gui_cvbs.h).
    char panel_view_a[64];       // 1 / 2 / 4 comma-separated views (Single / Split / Quad)
    char panel_view_b[64];
    char video_decoder_a[192];   // one decoder spec per panel, comma-separated
    char video_decoder_b[192];

    // Upstream v1.3.1 fields (rows appended in gui_settings_table.c).
    // CXADC gain per card, written to the card at capture start and live from
    // the sidebar Gain:/6dB: rows. -1 = never picked by the user: the driver's
    // current value is left alone (shown, not overwritten). level 0..31
    // (driver `level`), sixdb 0/1 (driver `sixdb`). Client-local: the rows act
    // on this machine's cards.
    int cxadc_level_card[2];
    int cxadc_sixdb_card[2];
    // Stop callout (net/gui_stop_callout.h): stop this recording when another
    // capture app on this machine announces its stop. Our own stops are always
    // announced. Machine-local.
    bool stop_callout_follow;
    // Magewell Pro Capture raw-ADC backend (mwadc). Kept on all platforms so
    // settings files stay portable; only used when ENABLE_MWADC is built.
    // gui_mwadc.c clamps every value where it uses it.
    int      mwadc_input_a;       // index into gui_mwadc_inputs[] for CH A
    int      mwadc_input_b;       // index for CH B, -1 = off
    int      mwadc_aa_mhz;        // anti-alias corner (MHz), 0 = filter off
    int      mwadc_input_offset;  // analog input offset before the ADCs, ADC codes: 120, 60, 0, -60
    int      mwadc_afe_gain;      // AFE 0x0C[4:0] analog gain 0..31 (31 = normal, 0 = widest range)
    int      mwadc_gain[3];       // CP gain per ADC, 2.8 fixed point (0x100 = 1.0)
    int      mwadc_offset[3];     // offset per ADC before the gain, quarter ADC codes -2047..+2048
    uint32_t mwadc_rate_hz;       // sample rate
    int      mwadc_bits;          // 10, or 8: two channels as RGB24
    char flac_chop_path[FILE_PATH_MAX]; // FLAC-Chop executable (or .app) for the copied
                                        // cut command; empty = look in its install locations
} gui_settings_t;

/* ----------------------------------------------------------------------------
 * Persistence (gui_settings.c: platform paths and file I/O)
 * -------------------------------------------------------------------------- */

// Settings persistence
void gui_settings_load(gui_settings_t *settings);
void gui_settings_save(const gui_settings_t *settings);
/* Restore local recording profile after leaving M-Client; never touches other modes. */
void gui_settings_restore_monitor_profile(gui_settings_t *settings);
void gui_settings_init_defaults(gui_settings_t *settings);

/* Regenerate every auto-derived output filename from the current base name and
 * tags. Deliberately does NOT append the record-start timestamp -- that is the
 * one intended difference from gui_record_apply_auto_names(), which does. The
 * two are separate implementations that must otherwise stay in lockstep;
 * --video-name-test checks they have not drifted. */
void gui_settings_refresh_auto_names(gui_settings_t *settings);
// Override the settings file path (e.g. from --config <path>). When set,
// gui_settings_load/save use this path instead of the platform default.
void gui_settings_set_override_path(const char *path);
// True when a --config override path is active (so startup logic can
// respect the config instead of forcing defaults like Local mode).
bool gui_settings_override_active(void);
// The settings file in use: the --config path, else the platform default.
const char *gui_settings_file_path(void);
// A hook gui_settings_save() runs on a COPY of the struct just before writing
// it, so values that must not persist stay out of the file while the struct
// in memory keeps them (gui_session.c: the --session overlay). NULL = none.
typedef void (*gui_settings_persist_filter_fn)(gui_settings_t *to_write);
void gui_settings_set_persist_filter(gui_settings_persist_filter_fn fn);
const char* gui_settings_get_desktop_path(void);
// True when path names an existing directory.
bool gui_settings_path_is_dir(const char *path);

// Best-effort folder picker for output_path. Returns true if changed.
bool gui_settings_choose_output_folder(gui_settings_t *settings);

// Best-effort file picker for playback_file_{a,b}. channel: 0=A, 1=B.
// Returns true if changed.
bool gui_settings_choose_playback_file(gui_settings_t *settings, int channel);

/* ----------------------------------------------------------------------------
 * Descriptor table (gui_settings_table.c)
 *
 * One entry per persisted key. The file writer, the file reader, the JSON
 * snapshot and the key/value setter all walk this table, so a setting cannot
 * exist in one of them without existing in the others.
 * -------------------------------------------------------------------------- */

/* A settings file larger than this is ignored on load (defaults are used),
 * and the writer never produces one: the whole table formats into a buffer
 * of this size. 256 KiB, upstream's own load limit since v1.2.6: three
 * FILE_PATH_MAX paths, JSON-escaped, no longer fit the old 32 KiB. */
#define GUI_SETTINGS_MAX_FILE_BYTES 262144

/* The file's first key (upstream v1.2.6, format 2): strings in the file are
 * JSON-escaped. A file without it is format 1, whose strings are raw (Windows
 * backslashes literal), and is read that way. Not a table row. */
#define GUI_SETTINGS_FORMAT_VERSION_KEY "settings_format_version"
#define GUI_SETTINGS_FORMAT_VERSION 2

typedef enum {
    GS_BOOL = 0,
    GS_INT,
    GS_U8,
    GS_U16,
    GS_U32,
    GS_U64,
    GS_FLOAT,
    GS_STR,
} gui_setting_type_t;

enum {
    /* Describes the machine running this GUI (display, monitor, its own
     * network role), never the capture: not published to a net client and
     * never sent to a server. */
    GS_CLIENT_LOCAL    = 1u << 0,
    /* Written to the file for compatibility but never read back: the value
     * in the file has no effect (this is how these keys behaved before the
     * table existed). Never published. */
    GS_WRITE_ONLY      = 1u << 1,
    /* Legacy alias: parsed from older files, never written or published. */
    GS_LOAD_ONLY       = 1u << 2,
    /* Published but not settable over the network (device_index: use the
     * /device command, which validates against the live device list). */
    GS_NO_REMOTE_SET   = 1u << 3,
    /* Changing it changes the auto-derived output names, so the caller
     * re-runs gui_settings_refresh_auto_names() afterwards. */
    GS_AUTO_NAME_INPUT = 1u << 4,
};

typedef struct gui_setting_desc gui_setting_desc_t;

/* Parse + validate + store `value` (the bare text: no quotes) into the field
 * this entry describes. strict is the network path: refuse instead of
 * clamping/truncating where the file loader would silently accept. On
 * failure write a short reason to err and return false. */
typedef bool (*gui_setting_parse_fn)(const gui_setting_desc_t *d, gui_settings_t *s,
                                     const char *value, bool strict,
                                     char *err, size_t errcap);

struct gui_setting_desc {
    const char *key;            /* key in the file and on the wire */
    uint8_t type;               /* gui_setting_type_t */
    uint8_t prec;               /* GS_FLOAT: printf precision */
    uint16_t flags;             /* GS_* */
    uint32_t offset;            /* offsetof(gui_settings_t, field) */
    uint32_t cap;               /* GS_STR: buffer size incl. NUL */
    gui_setting_parse_fn parse; /* NULL = generic by type */
};

/* The table and its length. */
const gui_setting_desc_t *gui_settings_table(size_t *count);
/* The entry for key, or NULL. */
const gui_setting_desc_t *gui_settings_find(const char *key);

/* Format the settings file (the exact layout gui_settings_save writes) into
 * buf. Returns the length the full text needs, like snprintf: a result >= cap
 * means it was truncated and must not be written. */
size_t gui_settings_format_file(const gui_settings_t *s, char *buf, size_t cap);

/* Apply every key found in content (settings-file syntax) over s, then run
 * the post-load migrations. Unknown keys are ignored, missing keys keep
 * their current value, the first occurrence of a key wins. */
void gui_settings_parse_text(gui_settings_t *s, const char *content);

/* The post-load migrations alone (forced-zero limits, port string mirrors,
 * legacy bit-depth derivation, base name default, auto-name refresh). */
void gui_settings_post_load(gui_settings_t *s);

/* Find "key": in content and copy the bare value (no quotes) into out.
 * json=false is the settings-file dialect (raw strings, no escapes);
 * json=true also decodes backslash escapes. Returns false when the key is
 * absent or the value is unterminated. */
bool gui_settings_find_value(const char *content, const char *key,
                             char *out, size_t cap, bool json);

/* Compact JSON object of every entry whose flags have none of exclude_flags
 * set (GS_LOAD_ONLY entries are never emitted). Strings are escaped. Returns
 * the needed length like snprintf. */
size_t gui_settings_to_json(const gui_settings_t *s, unsigned exclude_flags,
                            char *buf, size_t cap);

/* JSON-escape text into out (quotes, backslashes, control characters; no
 * surrounding quotes). Returns the needed length like snprintf. */
size_t gui_settings_json_escape(const char *text, char *out, size_t cap);

/* Parse and store one key. Returns 0 on success, -1 for an unknown key, -2
 * for an invalid value (err describes why). strict selects the network
 * rules (see gui_setting_parse_fn). */
int gui_settings_apply_key(gui_settings_t *s, const char *key, const char *value,
                           bool strict, char *err, size_t errcap);

/* The bare value text of one field, as apply_key would accept it. */
bool gui_settings_format_value(const gui_settings_t *s, const gui_setting_desc_t *d,
                               char *out, size_t cap);

/* True when a and b hold the same value for d's field. */
bool gui_settings_field_equal(const gui_settings_t *a, const gui_settings_t *b,
                              const gui_setting_desc_t *d);

/* Copy every table field with (or, when client_local is false, without) the
 * GS_CLIENT_LOCAL flag from src to dst. */
void gui_settings_copy_fields(gui_settings_t *dst, const gui_settings_t *src,
                              bool client_local);
/* Copy one table field from src to dst. */
void gui_settings_copy_field(gui_settings_t *dst, const gui_settings_t *src,
                             const gui_setting_desc_t *d);

/* A counter that gui_settings_save() bumps, so a peer can tell whether the
 * snapshot it holds is current. Starts at 1. */
uint32_t gui_settings_generation(void);
void gui_settings_bump_generation(void);

/* While suspended, gui_settings_save() only records that a save was asked
 * for. Un-suspending returns that flag (and clears it) so the caller can
 * save once, with the struct it actually wants persisted. */
bool gui_settings_suspend_save(bool suspend);
bool gui_settings_save_suspended(void);
void gui_settings_note_save_requested(void);

#endif /* GUI_SETTINGS_H */
