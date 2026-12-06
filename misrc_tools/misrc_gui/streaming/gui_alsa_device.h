/*
 * MISRC GUI - dongle audio device resolution
 *
 * The RTSP stream's audio must come from the same physical device as its
 * picture. That is what makes A/V sync free: one dongle, one clock. Get it
 * wrong on this host and you stream the CXADC clock-gen -- the RF audio path,
 * on a different clock entirely -- over the dongle's video.
 *
 * The stable identifier is the USB bus address. V4L2 reports it verbatim in
 * VIDIOC_QUERYCAP's bus_info, and ALSA prints the same string in
 * /proc/asound/cards:
 *
 *   v4l2   Bus info : usb-0000:00:14.0-13.3
 *   asound MacroSilicon MS210x at usb-0000:00:14.0-13.3, high speed
 *
 * Card INDICES are deliberately never used or stored. They move across reboots
 * and replugs, so a remembered hw:3,0 fails intermittently and points at
 * whatever card inherited the number -- the worst failure shape available.
 */

#ifndef GUI_ALSA_DEVICE_H
#define GUI_ALSA_DEVICE_H

#include <stddef.h>

/* Resolve the ALSA capture device sharing `v4l2_bus_info`'s USB address.
 *
 * `cards_text` is the content of /proc/asound/cards. Split out from the file
 * read so the matching can be tested against fixtures, including the two cases
 * that actually bite: a second card on the same controller, and card indices
 * moving between boots.
 *
 * Writes e.g. "dsnoop:CARD=MS210x,DEV=0,FORMAT=S16_LE,RATE=48000".
 *
 * dsnoop, because the dongle's audio has two consumers -- the RTSP stream and
 * the reference recording -- and a hw capture PCM opens once: without sharing,
 * whichever came second failed busy. alsa-lib adds the card and device to the
 * dsnoop IPC key, so two dongles never share a segment.
 *
 * FORMAT and RATE pinned, because a second dsnoop client copies the FIRST
 * opener's hardware parameters without checking them; pinned, it does not
 * matter which consumer opens first. Both dongles in use (em28xx's USB audio,
 * MS210x) capture only 48 kHz S16_LE stereo, which is also what the consumers
 * ask for, so no plug layer is needed.
 *
 * Returns 0 on success. On failure returns -1 and sets out to "" -- the caller
 * streams video-only and says why, rather than guessing at a device. */
int gui_alsa_resolve_from_cards(const char *cards_text, const char *v4l2_bus_info,
                                char *out, size_t cap);

/* As above, reading /proc/asound/cards and querying `video_device` for its
 * bus_info. Returns 0 on success, -1 if either lookup fails or no card shares
 * the address. */
int gui_alsa_resolve_for_video_device(const char *video_device, char *out, size_t cap);

/* Who holds the capture PCM of the card named in `device` (its "CARD=<id>"),
 * read from /proc/asound/card<N>/pcm0c/sub0/status and /proc/<pid>/comm.
 * Writes e.g. "pipewire (pid 5307)". Returns -1 and "" when the PCM is closed
 * or anything cannot be read. For an open failure's message only: with dsnoop
 * the owner is the first sharer, which may be a consumer that shares fine. */
int gui_alsa_capture_holder(const char *device, char *out, size_t cap);

/* One ALSA card, as /proc/asound/cards names it: the stable id (what a device
 * name is built from) and the driver's short name, for a picker's label. */
typedef struct {
    char id[32];      /* "wm_ref_audio" */
    char name[64];    /* "MS210x" */
    int  index;       /* this boot's index; for /proc lookups only, never stored */
} gui_alsa_card_t;

/* Every card in `cards_text` (/proc/asound/cards), in file order. Returns how
 * many were written to `out` (at most `max`). Pure, for fixtures. */
int gui_alsa_parse_cards(const char *cards_text, gui_alsa_card_t *out, int max);

/* The cards on this machine that have a capture PCM 0 (DEV=0, what the device
 * name below opens). Returns the count, 0 when there are none or off Linux. */
int gui_alsa_list_capture_cards(gui_alsa_card_t *out, int max);

/* The pinned dsnoop device name for a card id, the same shape the resolver
 * writes. Returns 0, or -1 (and "") if it does not fit. */
int gui_alsa_device_for_card(const char *card_id, char *out, size_t cap);

/* The card id inside a device name's "CARD=<id>". Returns 0, or -1 and "". */
int gui_alsa_card_id_of(const char *device, char *out, size_t cap);

#endif /* GUI_ALSA_DEVICE_H */
