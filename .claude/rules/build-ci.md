---
paths:
  - ".github/**"
  - "scripts/**"
  - "build/**"
  - "misrc_tools/meson.build"
  - "misrc_tools/meson_options.txt"
  - "misrc_tools/git-version.sh"
  - "misrc_tools/misrc_gui/core/gui_updater.*"
  - "docs/gdh-selfhosted-ci.md"
---

# Build, CI and deploy (fork-only)

The self-hosted CI and deploy, the AppImage and macOS builds, and self-update.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

`docs/gdh-selfhosted-ci.md`. `selfhosted-deploy.yml` runs on the org's own runners: `wm`
(Linux, every event), `cs0` (Linux, `main` + tags only), `air0` (macOS ARM64, `main` + tags
only, builds `~/Applications/MISRC.app`), `win0` (Windows x64, every event, MSYS2 MINGW64
build after upstream's `windows-exe` job, which itself moved to UCRT64 in v1.2.4; installs to
`%LOCALAPPDATA%\Programs\MISRC` + a Start Menu shortcut). win0 exists only to keep the fork
aligned with upstream's code and Windows CI, so it is to move to UCRT64 too (planned, not
done: the steps are in the CI doc's "Planned: move win0 from MINGW64 to UCRT64"; until then
`build-local.ps1` has no UCRT64 toolchain on win0). Since v1.2.7 win0 also needs pacman's
`opus` and `openh264`. Since v1.2.8 every build fetches liba52 (meson) and rtl-sdr (the deps
scripts) as SHA-256-pinned archives through `scripts/fetch-patched-dependency.py`; CI keeps them
in a per-runner `MISRC_DEP_CACHE` (`~/.cache/misrc/downloads`) and caps the rtl-sdr CMake build
with `CMAKE_BUILD_PARALLEL_LEVEL=8` (Reece accepted the downloads, 2026-12-01). PRs build and guard-test on wm and win0, and the merge run on those two promotes the PR's
tested build (tree-hash store, re-stamped version; `docs/gdh-selfhosted-ci.md` "Build once,
promote on merge") instead of rebuilding it. `bump-tag` mints
`v<upstream>-gdh.N` before the build legs so all resolve the same version; its logic is
`scripts/gdh-ci/bump-gdh-tag.sh`, which reads no global git config (wm's runners run as
`rdodge`, so steps after checkout see Reece's `~/.gitconfig`) and keeps harrypm's tags out of
`refs/tags`. Every same-repo PR runs it `--dry-run` on wm (job `tag-preview`). POSIX installs
are atomic into `~/.local/bin`; the GNOME launcher's `StartupWMClass` must equal
`MISRC_WINDOW_CLASS_TITLE` (guarded), and on native Wayland its file name must equal the app_id
`GUI_WAYLAND_APP_ID` (`misrc_gui.desktop`). Linux raylib is built with GLFW's Wayland AND X11
backends plus `scripts/patches/raylib-6.0-window-class.patch` (app_id, logical-size
framebuffer); every `InitWindow` goes after `gui_ui_prepare_window_platform()` (guarded).

- Self-update (upstream v1.2.7 `gui_updater.c`): GDH builds check and open the releases page
  but `gui_updater_install_asset` refuses any non-loopback asset (a0d70f0, guard "no
  self-install over a GDH build"); the loopback exception exists only for upstream's
  `update_cli` test. CI is the only installer on GDH hosts.

- AppImage container build: `APPIMAGE_BUILD_IMAGE=misrc-appimage-build:22.04
  scripts/build-appimage-local.sh` — stock `ubuntu:22.04` fails at `meson setup` (apt libFLAC
  1.3.3). The image is in `~/misrc-appimage-build/`, outside the repo. The container runs as
  root on a host-owned mount; a failed run can leave `.deps`, `.tmp`, `.ci-artifacts` root-owned.

- `scripts/build-local.sh` on macOS downloads and builds upstream's CXADC client library;
  `MISRC_SKIP_CXADC_CLIENT=1` (set in the deploy workflow: air0 has no CX card) skips it. Guarded.
