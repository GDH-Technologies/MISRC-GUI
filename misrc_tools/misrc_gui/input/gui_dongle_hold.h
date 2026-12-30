/*
 * GDH fork only: keep a capture dongle's sibling V4L2 nodes open.
 *
 * An analog dongle has two nodes: /dev/videoN (the picture) and /dev/vbiN (the
 * closed captions). The em28xx driver suspends the WHOLE dongle when the last
 * file on ONE node closes (em28xx_v4l2_close: v4l2_fh_is_singular_file looks
 * at that node only), even while the other node streams. So checking for
 * captions while the preview ran cut the picture off until it was reopened, and
 * a capture recorded an empty reference video (2026-12-30; mainline still does
 * it).
 *
 * Whoever streams from one node therefore holds every node of the same dongle,
 * and no close is ever the last one while the stream runs. The kernel does the
 * counting, so each user has a hold of its own, with no state shared between
 * threads or with the pop-out preview's process. A hold claims no buffers:
 * other programs can still stream from the node.
 *
 * Order matters. Open the hold BEFORE the stream starts (the first open of a
 * node reprograms the dongle) and close it AFTER the stream is closed.
 *
 * No project includes, so the guard suite compiles this module on its own.
 */
#ifndef GUI_DONGLE_HOLD_H
#define GUI_DONGLE_HOLD_H

#define GUI_DONGLE_HOLD_MAX 8

/* All zero means "holds nothing". */
typedef struct {
    int fd[GUI_DONGLE_HOLD_MAX];
    int count;
} gui_dongle_hold_t;

/* Opens the video and vbi nodes of the dongle that devnode ("/dev/video3")
 * belongs to, devnode included. Returns how many are held. Never fatal: a node
 * that cannot be opened is logged and skipped. Replaces what hold held. */
int  gui_dongle_hold_open(gui_dongle_hold_t *hold, const char *devnode);

/* Safe on an empty hold, and to call twice. */
void gui_dongle_hold_close(gui_dongle_hold_t *hold);

/* gui_dongle_hold_open() with the two directories given, for the harness. */
int  gui_dongle_hold_open_at(gui_dongle_hold_t *hold, const char *devnode,
                             const char *sysfs_dir, const char *dev_dir);

#endif /* GUI_DONGLE_HOLD_H */
