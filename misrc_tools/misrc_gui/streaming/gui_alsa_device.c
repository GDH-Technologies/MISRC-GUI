#include "gui_alsa_device.h"

#include <stdbool.h>
#include <stdio.h>
#include <string.h>

/* ---- matching (pure, fixture-testable) ----------------------------------- */

/* /proc/asound/cards is two lines per card:
 *
 *    3 [MS210x         ]: USB-Audio - MS210x
 *                         MacroSilicon MS210x at usb-0000:00:14.0-13.3, high speed
 *      ^ id in brackets                           ^ the bus address we match on
 *
 * The id comes from a header line, the address from the line following it.
 */

/* A card header line: an index, then a bracketed id. Continuation lines have no
 * bracket, so this is enough to tell them apart. */
static bool parse_card_id(const char *line, size_t line_len, char *id, size_t id_cap)
{
    const char *open = memchr(line, '[', line_len);
    if (open == NULL) return false;
    const char *close = memchr(open, ']', (size_t)(line + line_len - open));
    if (close == NULL) return false;

    const char *start = open + 1;
    const char *end = close;
    while (start < end && *start == ' ') start++;
    while (end > start && end[-1] == ' ') end--;   /* ids are space-padded */

    size_t len = (size_t)(end - start);
    if (len == 0 || len >= id_cap) return false;
    memcpy(id, start, len);
    id[len] = '\0';
    return true;
}

/* The address must be followed by a delimiter. Without this, port 13.3 matches
 * the card at port 13.30, which is a different device. */
static bool line_has_bus_address(const char *line, size_t line_len, const char *bus_info)
{
    size_t bus_len = strlen(bus_info);
    if (bus_len == 0 || bus_len > line_len) return false;

    for (size_t i = 0; i + bus_len <= line_len; i++) {
        if (memcmp(line + i, bus_info, bus_len) != 0) continue;
        size_t after = i + bus_len;
        if (after == line_len) return true;
        char c = line[after];
        if (c == ',' || c == ' ' || c == '\t' || c == '\r' || c == '\n') return true;
    }
    return false;
}

int gui_alsa_device_for_card(const char *card_id, char *out, size_t cap)
{
    if (out == NULL || cap == 0) return -1;
    out[0] = '\0';
    if (card_id == NULL || card_id[0] == '\0') return -1;
    int n = snprintf(out, cap, "dsnoop:CARD=%s,DEV=0,FORMAT=S16_LE,RATE=48000", card_id);
    if (n < 0 || (size_t)n >= cap) {
        out[0] = '\0';   /* a truncated device name is not a device name */
        return -1;
    }
    return 0;
}

int gui_alsa_card_id_of(const char *device, char *out, size_t cap)
{
    if (out == NULL || cap == 0) return -1;
    out[0] = '\0';
    if (device == NULL) return -1;
    const char *k = strstr(device, "CARD=");
    if (k == NULL) return -1;
    k += 5;
    size_t id_len = strcspn(k, ",'\"} ");
    if (id_len == 0 || id_len >= cap) return -1;
    memcpy(out, k, id_len);
    out[id_len] = '\0';
    return 0;
}

/* The header line's text after "]: <driver> - ", trimmed: the card's short
 * name ("MS210x", "USB 2828x Audio Device"). Falls back to the id. */
static void parse_card_name(const char *line, size_t line_len, char *name, size_t cap)
{
    name[0] = '\0';
    const char *close = memchr(line, ']', line_len);
    if (close == NULL) return;
    const char *end = line + line_len;
    const char *dash = NULL;
    for (const char *q = close; q + 2 < end; q++) {
        if (q[0] == ' ' && q[1] == '-' && q[2] == ' ') { dash = q + 3; break; }
    }
    if (dash == NULL) return;
    while (dash < end && *dash == ' ') dash++;
    while (end > dash && (end[-1] == ' ' || end[-1] == '\r')) end--;
    size_t len = (size_t)(end - dash);
    if (len >= cap) len = cap - 1;
    memcpy(name, dash, len);
    name[len] = '\0';
}

int gui_alsa_parse_cards(const char *cards_text, gui_alsa_card_t *out, int max)
{
    if (cards_text == NULL || out == NULL || max <= 0) return 0;
    int n = 0;
    for (const char *p = cards_text; *p != '\0' && n < max;) {
        const char *nl = strchr(p, '\n');
        size_t line_len = nl ? (size_t)(nl - p) : strlen(p);
        gui_alsa_card_t *c = &out[n];
        int index = -1;
        if (parse_card_id(p, line_len, c->id, sizeof(c->id)) && sscanf(p, " %d", &index) == 1) {
            c->index = index;
            parse_card_name(p, line_len, c->name, sizeof(c->name));
            if (c->name[0] == '\0') snprintf(c->name, sizeof(c->name), "%s", c->id);
            n++;
        }
        if (nl == NULL) break;
        p = nl + 1;
    }
    return n;
}

int gui_alsa_resolve_from_cards(const char *cards_text, const char *v4l2_bus_info,
                                char *out, size_t cap)
{
    if (out == NULL || cap == 0) return -1;
    out[0] = '\0';
    if (cards_text == NULL || v4l2_bus_info == NULL || v4l2_bus_info[0] == '\0') return -1;

    char current_id[64] = {0};
    const char *p = cards_text;

    while (*p != '\0') {
        const char *nl = strchr(p, '\n');
        size_t line_len = nl ? (size_t)(nl - p) : strlen(p);

        char id[64];
        if (parse_card_id(p, line_len, id, sizeof(id))) {
            snprintf(current_id, sizeof(current_id), "%s", id);
        }

        if (current_id[0] != '\0' && line_has_bus_address(p, line_len, v4l2_bus_info)) {
            return gui_alsa_device_for_card(current_id, out, cap);
        }

        if (nl == NULL) break;
        p = nl + 1;
    }
    return -1;
}

/* ---- the live lookup ------------------------------------------------------ */

#if defined(__linux__)

#include <fcntl.h>
#include <linux/videodev2.h>
#include <sys/ioctl.h>
#include <unistd.h>

static int read_whole_file(const char *path, char *buf, size_t cap)
{
    FILE *f = fopen(path, "r");
    if (f == NULL) return -1;
    size_t n = fread(buf, 1, cap - 1, f);
    fclose(f);
    buf[n] = '\0';
    return 0;
}

int gui_alsa_resolve_for_video_device(const char *video_device, char *out, size_t cap)
{
    if (out == NULL || cap == 0) return -1;
    out[0] = '\0';
    if (video_device == NULL || video_device[0] == '\0') return -1;

    /* Read-only and non-blocking: QUERYCAP needs neither streaming rights nor
     * exclusivity, so this is safe while the preview owns the device. */
    int fd = open(video_device, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return -1;

    struct v4l2_capability capability;
    memset(&capability, 0, sizeof(capability));
    int rc = ioctl(fd, VIDIOC_QUERYCAP, &capability);
    close(fd);
    if (rc < 0) return -1;

    char bus_info[64];
    snprintf(bus_info, sizeof(bus_info), "%s", (const char *)capability.bus_info);
    if (bus_info[0] == '\0') return -1;

    char cards[8192];
    if (read_whole_file("/proc/asound/cards", cards, sizeof(cards)) != 0) return -1;

    return gui_alsa_resolve_from_cards(cards, bus_info, out, cap);
}

int gui_alsa_capture_holder(const char *device, char *out, size_t cap)
{
    if (out == NULL || cap == 0) return -1;
    out[0] = '\0';
    if (device == NULL) return -1;

    /* The card id inside "...CARD=<id>,..." */
    char want[64];
    if (gui_alsa_card_id_of(device, want, sizeof(want)) != 0) return -1;

    /* Its index, from the header line carrying that id. */
    char cards[8192];
    if (read_whole_file("/proc/asound/cards", cards, sizeof(cards)) != 0) return -1;
    int index = -1;
    for (const char *p = cards; *p != '\0';) {
        const char *nl = strchr(p, '\n');
        size_t line_len = nl ? (size_t)(nl - p) : strlen(p);
        char id[64];
        if (parse_card_id(p, line_len, id, sizeof(id)) && strcmp(id, want) == 0) {
            int n = -1;
            if (sscanf(p, " %d", &n) == 1) index = n;
            break;
        }
        if (nl == NULL) break;
        p = nl + 1;
    }
    if (index < 0) return -1;

    char path[96];
    snprintf(path, sizeof(path), "/proc/asound/card%d/pcm0c/sub0/status", index);
    char status[1024];
    if (read_whole_file(path, status, sizeof(status)) != 0) return -1;
    const char *op = strstr(status, "owner_pid");
    if (op == NULL) return -1;            /* "closed": nobody holds it */
    op = strchr(op, ':');
    int pid = 0;
    if (op == NULL || sscanf(op + 1, " %d", &pid) != 1 || pid <= 0) return -1;

    char comm_path[64], comm[64] = "";
    snprintf(comm_path, sizeof(comm_path), "/proc/%d/comm", pid);
    if (read_whole_file(comm_path, comm, sizeof(comm)) == 0) {
        comm[strcspn(comm, "\n")] = '\0';
    }
    snprintf(out, cap, "%s (pid %d)", comm[0] ? comm : "unknown", pid);
    return 0;
}

int gui_alsa_list_capture_cards(gui_alsa_card_t *out, int max)
{
    if (out == NULL || max <= 0) return 0;
    char cards[8192];
    if (read_whole_file("/proc/asound/cards", cards, sizeof(cards)) != 0) return 0;
    gui_alsa_card_t all[32];
    int n_all = gui_alsa_parse_cards(cards, all, 32);
    int n = 0;
    for (int i = 0; i < n_all && n < max; i++) {
        /* DEV=0 is what the device name opens; a card with no capture PCM 0
         * (an HDMI audio output) cannot be recorded from. */
        char path[64];
        snprintf(path, sizeof(path), "/proc/asound/card%d/pcm0c", all[i].index);
        if (access(path, F_OK) != 0) continue;
        out[n++] = all[i];
    }
    return n;
}

#else

int gui_alsa_list_capture_cards(gui_alsa_card_t *out, int max)
{
    (void)out;
    (void)max;
    return 0;
}

int gui_alsa_resolve_for_video_device(const char *video_device, char *out, size_t cap)
{
    (void)video_device;
    if (out != NULL && cap > 0) out[0] = '\0';
    return -1;
}

int gui_alsa_capture_holder(const char *device, char *out, size_t cap)
{
    (void)device;
    if (out != NULL && cap > 0) out[0] = '\0';
    return -1;
}

#endif /* __linux__ */
