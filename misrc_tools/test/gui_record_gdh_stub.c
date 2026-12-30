/*
 * GDH fork: no-op stand-ins for what output/gui_record_gdh.c calls (reference
 * video, captions, the V4L2 preview, capture metadata and the sidecar), for
 * upstream's harnesses that compile gui_record.c on its own
 * (gui_record_paths_test.c). Every feature reads as "off": no video, no
 * captions, no preview, an empty unlinked metadata snapshot, and the sidecar
 * reports a write failure (the harness never enables it).
 */
#include "../misrc_gui/output/gui_video_record.h"
#include "../misrc_gui/output/gui_cc_record.h"
#include "../misrc_gui/output/gui_capture_sidecar.h"
#include "../misrc_gui/input/gui_dongle_hold.h"
#include "../misrc_gui/input/gui_preview_v4l2.h"
#include "../misrc_gui/core/gui_capture_meta.h"
#include "../misrc_gui/streaming/gui_alsa_device.h"

#include <stdlib.h>
#include <string.h>

int gui_alsa_resolve_for_video_device(const char *video_device, char *out, size_t cap) {
    (void)video_device;
    if (out && cap) out[0] = '\0';
    return -1;
}

const char *gui_cc_record_device(void) { return ""; }
void gui_cc_record_finish(void) {}
gui_cc_record_status_t gui_cc_record_get_status(void) {
    gui_cc_record_status_t s;
    memset(&s, 0, sizeof(s));
    return s;
}
void gui_cc_record_invalidate_probe(void) {}
cc_probe_state_t gui_cc_record_probe(void) { return (cc_probe_state_t)0; }
const char *gui_cc_record_probe_hint(void) { return "captions are not built into this harness"; }
void gui_cc_record_request_stop(void) {}
void gui_cc_record_set_device(const char *path) { (void)path; }
void gui_cc_record_set_ffmpeg(const char *path) { (void)path; }
void gui_cc_record_set_preview_device(const char *path) { (void)path; }
int gui_cc_record_start(const char *device, const char *out_path, char *err, size_t err_cap) {
    (void)device; (void)out_path;
    if (err && err_cap) err[0] = '\0';
    return -1;
}

int gui_dongle_hold_open(gui_dongle_hold_t *hold, const char *devnode) {
    (void)hold; (void)devnode;
    return 0;
}
void gui_dongle_hold_close(gui_dongle_hold_t *hold) { (void)hold; }

int gui_preview_connect(void) { return -1; }
preview_status_t gui_preview_get_status(void) {
    preview_status_t s;
    memset(&s, 0, sizeof(s));
    s.state = PREVIEW_STATE_UNSUPPORTED;
    return s;
}
void gui_preview_hold_acquire(void) {}
void gui_preview_hold_release(void) {}
void gui_preview_init(const char *argv0) { (void)argv0; }
uint32_t gui_preview_negotiated_pitch(void) { return 0; }
void gui_preview_refresh_devices(void) {}

void gui_video_encode_opts_from_settings(const gui_settings_t *s, video_encode_opts_t *o) {
    (void)s;
    if (o) memset(o, 0, sizeof(*o));
}
void gui_video_encode_summary(const video_encode_opts_t *o, char *buf, size_t cap) {
    (void)o;
    if (buf && cap) buf[0] = '\0';
}
const char *gui_video_record_cc_ffmpeg_path(void) { return ""; }
void gui_video_record_finish(void) {}
gui_video_record_status_t gui_video_record_get_status(void) {
    gui_video_record_status_t s;
    memset(&s, 0, sizeof(s));
    return s;
}
bool gui_video_record_probe(void) { return false; }
void gui_video_record_set_ffmpeg_path(const char *path) { (void)path; }
int gui_video_record_start(const char *out_path, const video_encode_opts_t *enc,
                           uint32_t width, uint32_t height, uint32_t pitch,
                           uint32_t fps_num, uint32_t fps_den,
                           const char *audio_device, char *err, size_t err_cap) {
    (void)out_path; (void)enc; (void)width; (void)height; (void)pitch;
    (void)fps_num; (void)fps_den; (void)audio_device;
    if (err && err_cap) err[0] = '\0';
    return -1;
}
uint64_t gui_video_record_output_bytes(void) { return 0; }

void gui_capture_meta_snapshot(gui_capture_meta_t *out) {
    if (out) memset(out, 0, sizeof(*out));
}
const gui_capture_meta_field_t *gui_capture_meta_fields(size_t *count) {
    if (count) *count = 0;
    return NULL;
}
size_t gui_capture_meta_format_log_value(const gui_capture_meta_t *m,
                                         const gui_capture_meta_field_t *f,
                                         char *out, size_t cap) {
    (void)m; (void)f;
    if (out && cap) out[0] = '\0';
    return 0;
}
const char *gui_capture_meta_operator_source_name(gui_meta_operator_source_t src) {
    (void)src;
    return "unset";
}
bool gui_capture_meta_rf_request(const gui_capture_meta_t *m, bool *a, bool *b) {
    (void)m; (void)a; (void)b;
    return false;
}
void gui_capture_meta_mark_used(void) {}

const char *gui_capture_sidecar_basename(const char *path) {
    if (!path) return "";
    const char *slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
}
char *gui_capture_sidecar_format_alloc(const gui_capture_sidecar_t *s, size_t *len_out) {
    (void)s;
    if (len_out) *len_out = 0;
    return NULL;
}
bool gui_capture_sidecar_write_atomic(const char *path, const char *text, size_t len,
                                      char *err, size_t errcap) {
    (void)path; (void)text; (void)len;
    if (err && errcap) err[0] = '\0';
    return false;
}
