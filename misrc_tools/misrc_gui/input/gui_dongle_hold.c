/*
 * GDH fork only: keep a capture dongle's sibling V4L2 nodes open.
 * See gui_dongle_hold.h for the driver behaviour this works around.
 */

#include "gui_dongle_hold.h"

#include <string.h>

#if defined(__linux__) && !defined(__ANDROID__)

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

/* The device behind a node. Two nodes of one USB interface share it. */
static bool hold_parent(const char *sysfs_dir, const char *name, char out[PATH_MAX])
{
    char link[PATH_MAX];
    int n = snprintf(link, sizeof(link), "%s/%s/device", sysfs_dir, name);
    if (n < 0 || (size_t)n >= sizeof(link)) return false;
    return realpath(link, out) != NULL;
}

int gui_dongle_hold_open_at(gui_dongle_hold_t *hold, const char *devnode,
                            const char *sysfs_dir, const char *dev_dir)
{
    if (!hold) return 0;
    gui_dongle_hold_close(hold);
    if (!devnode || !devnode[0]) return 0;

    const char *base = strrchr(devnode, '/');
    base = base ? base + 1 : devnode;

    char want[PATH_MAX];
    if (!base[0] || !hold_parent(sysfs_dir, base, want)) return 0;

    DIR *d = opendir(sysfs_dir);
    if (!d) return 0;
    struct dirent *e;
    while ((e = readdir(d)) != NULL && hold->count < GUI_DONGLE_HOLD_MAX) {
        if (strncmp(e->d_name, "video", 5) != 0 && strncmp(e->d_name, "vbi", 3) != 0) continue;

        char parent[PATH_MAX];
        if (!hold_parent(sysfs_dir, e->d_name, parent) || strcmp(parent, want) != 0) continue;

        char node[PATH_MAX];
        int n = snprintf(node, sizeof(node), "%s/%s", dev_dir, e->d_name);
        if (n < 0 || (size_t)n >= sizeof(node)) continue;

        /* CLOEXEC: ffmpeg must not inherit the hold and outlive it. */
        int fd = open(node, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) {
            fprintf(stderr, "[dongle] cannot hold %s: %s; closing it elsewhere may stop %s\n",
                    node, strerror(errno), devnode);
            continue;
        }
        hold->fd[hold->count++] = fd;
    }
    closedir(d);
    return hold->count;
}

int gui_dongle_hold_open(gui_dongle_hold_t *hold, const char *devnode)
{
    return gui_dongle_hold_open_at(hold, devnode, "/sys/class/video4linux", "/dev");
}

void gui_dongle_hold_close(gui_dongle_hold_t *hold)
{
    if (!hold) return;
    for (int i = 0; i < hold->count; i++) close(hold->fd[i]);
    memset(hold, 0, sizeof(*hold));
}

#else /* no V4L2 */

int gui_dongle_hold_open_at(gui_dongle_hold_t *hold, const char *devnode,
                            const char *sysfs_dir, const char *dev_dir)
{
    (void)devnode; (void)sysfs_dir; (void)dev_dir;
    gui_dongle_hold_close(hold);
    return 0;
}

int gui_dongle_hold_open(gui_dongle_hold_t *hold, const char *devnode)
{
    return gui_dongle_hold_open_at(hold, devnode, "", "");
}

void gui_dongle_hold_close(gui_dongle_hold_t *hold)
{
    if (hold) memset(hold, 0, sizeof(*hold));
}

#endif
