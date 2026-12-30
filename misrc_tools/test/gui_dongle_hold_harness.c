/*
 * Dongle hold harness (Linux only; compiled and run by ci_guard_tests.py
 * together with gui_dongle_hold.c, standalone).
 *
 * argv[1] is a scratch directory. A fake sysfs and /dev are built in it: dongle
 * A has video3 and vbi0, dongle B has video1 and video2. Holding A's video node
 * must hold A's two nodes, nothing of B's, close-on-exec, and let go of
 * everything on close. See gui_dongle_hold.h for the driver bug this is about.
 */
#include "gui_dongle_hold.h"

#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int s_failed;
static char s_root[256], s_sys[300], s_dev[300];

#define CHECK(cond, ...) do { if (!(cond)) { \
    printf("FAIL line %d: ", __LINE__); printf(__VA_ARGS__); printf("\n"); s_failed = 1; } } while (0)

static void must(int rc, const char *what) { if (rc != 0) { perror(what); exit(2); } }

static void make_node(const char *name, const char *usb, int with_dev)
{
    char p[1024], target[1024];
    snprintf(p, sizeof(p), "%s/%s", s_root, usb);
    if (access(p, F_OK) != 0) must(mkdir(p, 0755), p);
    snprintf(target, sizeof(target), "%s", p);
    snprintf(p, sizeof(p), "%s/%s", s_sys, name);
    must(mkdir(p, 0755), p);
    snprintf(p, sizeof(p), "%s/%s/device", s_sys, name);
    must(symlink(target, p), p);
    if (!with_dev) return;
    snprintf(p, sizeof(p), "%s/%s", s_dev, name);
    int fd = open(p, O_CREAT | O_WRONLY, 0644);
    if (fd < 0) { perror(p); exit(2); }
    close(fd);
}

/* How many of the hold's descriptors are open on dev/<name>. */
static int held(const gui_dongle_hold_t *h, const char *name)
{
    char want[1024];
    struct stat a, b;
    int n = 0;
    snprintf(want, sizeof(want), "%s/%s", s_dev, name);
    if (stat(want, &a) != 0) return -1;
    for (int i = 0; i < h->count; i++)
        if (fstat(h->fd[i], &b) == 0 && a.st_ino == b.st_ino && a.st_dev == b.st_dev) n++;
    return n;
}

int main(int argc, char **argv)
{
    if (argc < 2) return 2;
    snprintf(s_root, sizeof(s_root), "%s", argv[1]);
    snprintf(s_sys, sizeof(s_sys), "%s/sys", s_root);
    snprintf(s_dev, sizeof(s_dev), "%s/dev", s_root);
    must(mkdir(s_sys, 0755), s_sys);
    must(mkdir(s_dev, 0755), s_dev);
    make_node("video3", "usb-a", 1);
    make_node("vbi0", "usb-a", 1);
    make_node("radio0", "usb-a", 1);     /* same dongle, not a streaming node */
    make_node("video1", "usb-b", 1);
    make_node("video2", "usb-b", 1);
    make_node("video9", "usb-c", 0);     /* in sysfs, gone from /dev */

    gui_dongle_hold_t h = {0};
    gui_dongle_hold_close(&h);                       /* empty: must not close fd 0 */
    CHECK(fcntl(0, F_GETFD) != -1, "closing an empty hold closed stdin");

    CHECK(gui_dongle_hold_open_at(&h, "/dev/video3", s_sys, s_dev) == 2, "held %d nodes", h.count);
    CHECK(held(&h, "video3") == 1, "video3 not held");
    CHECK(held(&h, "vbi0") == 1, "vbi0 not held");
    CHECK(held(&h, "video1") == 0 && held(&h, "video2") == 0, "another dongle's node is held");
    for (int i = 0; i < h.count; i++)
        CHECK(fcntl(h.fd[i], F_GETFD) & FD_CLOEXEC, "a child would inherit the hold");

    /* Reopening replaces: the first two descriptors must not leak. */
    int probe = open("/dev/null", O_RDONLY);
    close(probe);
    CHECK(gui_dongle_hold_open_at(&h, "/dev/vbi0", s_sys, s_dev) == 2, "from vbi0: %d", h.count);
    int again = open("/dev/null", O_RDONLY);
    CHECK(again == probe, "reopening leaked a descriptor (%d, was %d)", again, probe);
    close(again);

    int fds[2] = { h.fd[0], h.fd[1] };
    gui_dongle_hold_close(&h);
    CHECK(h.count == 0, "count %d after close", h.count);
    CHECK(fcntl(fds[0], F_GETFD) == -1 && fcntl(fds[1], F_GETFD) == -1, "still open after close");
    gui_dongle_hold_close(&h);

    CHECK(gui_dongle_hold_open_at(&h, "/dev/video9", s_sys, s_dev) == 0, "a missing node was held");
    CHECK(gui_dongle_hold_open_at(&h, "/dev/video77", s_sys, s_dev) == 0, "an unknown node was held");
    CHECK(gui_dongle_hold_open_at(&h, "", s_sys, s_dev) == 0, "no node, yet something is held");
    CHECK(gui_dongle_hold_open_at(&h, NULL, s_sys, s_dev) == 0, "NULL node, yet something is held");

    printf("%s\n", s_failed ? "FAILED" : "dongle hold harness passed");
    return s_failed;
}
