# MISRC-GUI — GDH fork, project instructions

This is `GDH-Technologies/MISRC-GUI`, a fork of `harrypm/MISRC-GUI` (remote `upstream`;
`origin` and `gdh` are the same fork URL). The goal is upstream contribution and a thin fork:
every change is either bound for harrypm's repo or a GDH-only surface that must never ride
an upstream PR. `.claude/rules/upstream.md` is the policy. When this file and a script
disagree, the scripts and `.github/workflows/selfhosted-deploy.yml` are ground truth.

## Direction

Since the v1.2.8 sync (Reece, 2026-12-01) the fork is **upstream-first**: where upstream
has an equivalent, upstream's implementation is the one in the tree (record path, ring buffer,
CXADC per-card loop, net client record model, gui_audio WAV record). The fork keeps only
what upstream lacks or what Reece chose to keep: the net server (`/settings`, `/set`, client
view, the write-tap feeder into upstream's fanout, `--net-serve`) and so the settings descriptor table, streaming, the
V4L2 preview, USB reference video + captions, capture metadata, the priority clamp, CI/deploy,
and three hunks inside upstream code (spill on a LOCAL disk, true FLAC `total_samples`, no
self-install). Do not defend an older fork divergence on a sync without asking.

MISRC-GUI is GDH's only capture tool and operator seat. The Python `capture-node`
service was retired in 2026-11; the toolkit still reads its old captures. The
capture-host files capture-node used to install (the 70- udev rules with the clockgen's
ALSA id `<host>_cg_audio`, `/etc/asound.conf`, the WirePlumber clockgen policy) are now
`scripts/gdh-host/install.sh`'s, at the same paths, and the rig wiring is
`scripts/gdh-host/rigs.md`. Keep GDH specifics (hostnames, fleet, archival policy) out of
any code that could go upstream.

Fork-only surfaces: `misrc_tools/misrc_gui/streaming/`, `misrc_tools/misrc_gui/input/
gui_preview_v4l2.c`, `misrc_tools/misrc_gui/input/gui_preview_sdtv.{c,h}`,
`misrc_tools/misrc_gui/input/gui_dongle_hold.{c,h}`,
`misrc_tools/misrc_gui/output/gui_video_record.c`,
`misrc_tools/misrc_gui/visualization/gui_preview_panel.c`,
`misrc_tools/misrc_gui/ui/gui_usbref_settings.{c,h}`,
`misrc_tools/misrc_gui/core/gui_capture_meta.{c,h}`, `misrc_tools/misrc_gui/output/gui_capture_sidecar.{c,h}`,
`misrc_tools/misrc_gui/ui/gui_capture_meta_panel.{c,h}`,
`misrc_tools/misrc_gui/output/gui_record_gdh.c` (the fork part of the record path, #included
by upstream's `gui_record.c`; v1.2.8 sync) and `misrc_tools/test/gui_record_gdh_stub.c`,
`.github/workflows/selfhosted-deploy.yml`, `docs/gdh-*`, `docs/superpowers/`,
`scripts/fetch-mediamtx.sh`, `scripts/gdh-host/`, `scripts/gdh-ci/`, `.claude/`, `.clangd`.

## Commands

```bash
scripts/build-appimage-local.sh --native   # once: build vendored hsdaoh/raylib into .deps/install-appimage-local
scripts/build-local.sh [--all] [--clean]   # native meson build + smoke test -> build-local/misrc_gui
build-local/misrc_gui --smoke-test         # exit 0 = init + teardown OK, no window needed
python3 misrc_tools/test/ci_guard_tests.py --static-only                                  # the guard suite
python3 misrc_tools/test/ci_guard_tests.py --post-build --gui-path build-local/misrc_gui  # + binary introspection
build-local/misrc_gui --rtsp-soak          # capture-path acceptance: RF throughput stream-off vs stream-on
```

Windows host (MSYS2 at `C:\msys64`, packages per `build.yml`'s `windows-exe` job; upstream moved
that job and both scripts from MINGW64 to UCRT64 in v1.2.4, preferring `/ucrt64` and falling back
to `/mingw64`):
`pwsh -File scripts/build-local.ps1 [-All] [-Clean]` builds `.deps/install` via
`scripts/build-deps-windows.sh` and then `build-local/misrc_gui.exe`, running `--smoke-test`
itself; guards are `python misrc_tools/test/ci_guard_tests.py --static-only` and
`--post-build --gui-path build-local/misrc_gui.exe`. The clone must have
`git config core.autocrlf false` (Git for Windows' system default is `true`, which checks out
every `.sh` as CRLF and breaks it under MSYS2 bash). Streaming, V4L2 preview, video record and
mediamtx are compiled-out stubs on Windows, so the `--rtsp-*`, `--preview-*`, `--video-*` and
`--mediamtx-test` modes prove nothing there.

In a worktree, Claude Code's native worktree creation links `.deps/install` from the main
checkout (`worktree.symlinkDirectories` in `.claude/settings.json`), so the same commands work.
Without the symlink:
`PKG_CONFIG_PATH=/home/rdodge/Repos/MISRC-GUI/.deps/install/lib/pkgconfig meson setup <scratch> misrc_tools`.
Meson then warns it "fell back to system hsdaoh" — that is its literal `.deps/install`-under-
source check; the vendored library is what links.

## Layout

- Meson root is **`misrc_tools/`**, not the repo root. Root `build/` is tracked source
  (`build-static.sh`, `install-udev-rules.sh`) — never configure into it. Build dirs are
  `build-local/`, `build-fedora/` (gitignored).
- `misrc_tools/misrc_gui/` — `core` (app, settings, main loop) · `input` (hsdaoh, cxadc +
  clockgen, DdD, v4l2 preview) · `processing` (extraction) · `output` (FLAC/raw/WAV record,
  video record) · `signal` (headswitch lock, demod) · `streaming` (mediamtx supervisor, RTSP
  publisher, tap mux — fork) · `net` (server/client mode — upstream, unproven) · `ui`
  (raylib + Clay) · `visualization` · `dev/dev_notes_README.md` (upstream's constraints).
- `misrc_tools/common/` — shared capture core: `buffer_manager`, `flac_writer`, `wave`.
- `third_party/{hsdaoh,tape-decode-rs}` — vendored; changes go to their own upstreams.
- `.deps/` exists only in the main checkout. `librtlsdr` is optional (not installed here;
  the RTL-SDR backend compiles out, the Demod panel still builds).

## Rules by area

Area guidance is in `.claude/rules/`, one file per area. In a session started in this repo, a
rule loads by itself when a file it covers is opened. **In a session started in another repo
with this one attached, it does not load: read the rule for the area before planning or editing
there.** Read it first, too, when planning a change before any file is open.

| Rule | Read before touching |
| --- | --- |
| `upstream.md` (always loaded) | anything bound for harrypm's repo, or a file upstream owns |
| `upstream-hard-rules.md` | any source, script, doc or vendored dependency: upstream's HARD rules by release |
| `testing.md` | running or writing tests; the guard suite, meson tests, headless and automation modes |
| `capture.md` | CXADC cards: rates, gain, the Windows and macOS backends |
| `record.md` | the record path, FLAC and RAW output, recording locks, the stop callout |
| `net.md` | net mode: the legacy server, the fanout, the client, Monitor & Remote |
| `settings.md` | a settings field, the settings file format, capture metadata |
| `ui.md` | UI scale and Wayland, text measure and draw, Linux launch |
| `usbref-streaming.md` | USB reference video and audio, the dongle's nodes, child processes, mediamtx |
| `build-ci.md` | CI and deploy, the AppImage and macOS builds, self-update |

## Upstream relationship

- `git fetch upstream`. Sync with `/sync-upstream` (branch `chore/merge-upstream-YYYY-MM-DD`,
  merge `upstream/main`, guards + smoke, PR). Upstream moves fast (~80 commits/month, one
  maintainer): sync weekly and before any upstream PR.
- Upstream PRs go through `/upstream-pr`: branch from `upstream/main`, cherry-pick, no
  fork-only paths in the diff, honour `.github/CI_RULES.md` (six targets — ubuntu AppImage,
  Windows x64 + arm64, macOS arm64 + Intel, Android APK; version strings only via
  `misrc_tools/git-version.sh`; actions pinned `@vN`, no retired runner images).
- **Never edit `.github/workflows/build.yml`.** It is upstream's, kept byte-identical and
  disabled as a repo setting (`gh workflow disable`), and `ci_guard_tests.py`
  substring-matches it. Fork CI lives in `selfhosted-deploy.yml`.
- `misrc_tools/misrc_gui/dev/prompt_*.md` are harrypm's agent working logs (at the repo
  root as `PROMPT_*.md` until v1.2.2): read, never edit. Upstream's rule
  (`dev/README.md`) is that every prompt log, bug-tracking note and lock-step note lives
  in `dev/`, never the repo root; the fork's own notes still go in `docs/gdh-*`. Since
  v1.2.6 upstream also writes dated session logs to a repo-root `prompt_logs/` (and one
  `prompt_readme_*.md` at the root): upstream-owned too, read, never edit.

## CI and deploy (fork-only)

`docs/gdh-selfhosted-ci.md` is the map, and `.claude/rules/build-ci.md` holds the working rules:
the runners, what a PR and a merge build, the version tag, and the installers. The merge to
`main` is the deploy.

## Testing

- The guard suite, `misrc_tools/test/ci_guard_tests.py`, is the real test surface. Its counts,
  the meson tests, the fork's test adaptations and every headless and automation mode are in
  `.claude/rules/testing.md`.
- `--smoke-test` after every build. `--rtsp-soak` is the acceptance test for anything that
  touches the capture path; run it and quote the numbers.
- No formatter — there is no `.clang-format` upstream or here. Match the surrounding code.
- Two hooks enforce this automatically (`.claude/settings.json`): `guards-on-edit.py` runs
  `--static-only` after any edit to a guard-matched file (the deploy workflow, `meson.build`,
  `scripts/build-*`, `git-version.sh`, the suite and its harnesses); `build-on-stop.sh` refuses
  to end a turn while C sources differ from `origin/main` until an incremental build and
  `--smoke-test` pass. `MISRC_GUARDS_ON_EDIT=0` / `MISRC_BUILD_ON_STOP=0` disable them for a
  session. They fire only when MISRC-GUI is the session's main folder. As an extra folder
  in a multi-repo session (for example a Claude Desktop environment), neither runs, so run
  `/build` and the guards yourself.
- Agents: `capture-path-verifier` (runtime checks), `dev-notes-auditor` (static check of the
  five constraints below), `upstream-diff-curator` (the gate before `/upstream-pr`). Skills:
  `/build`, `/guard`.

## Gotchas

Upstream's standing constraints (`misrc_tools/misrc_gui/dev/dev_notes_README.md`; small
callback-gating edits have silently broken GUI feeds before):

- MISRC frame mode: only drop frames when `result.error_count > 0 && result.report_errors`.
  Rejecting tolerated CRC-only frames stalls the GUI RF feed while the CLI still works.
- Keep capture heartbeat updates early in the callback (after buffer/null checks, before
  width/height early returns), or you get false timeout/reconnect loops.
- After any `capture_handler_init(&s_capture_handler)` during GUI capture start, restore
  `atomic_store(&s_capture_handler.capture_audio, true);` or the audio-monitor path is empty.
- Validate RF and monitor audio as separate checks after capture-path edits.
- Minimal, isolated fixes in `frame_parser`, `gui_capture`, `gui_extract`, `gui_audio`.

Everything else that was listed here is in the rule for its area: see "Rules by area".

## Worktrees and git hygiene

- Worktrees are Claude Code's native ones (`claude --worktree`, `EnterWorktree`, Desktop's
  Worktree box), under `.claude/worktrees/`. They branch from `origin/main`
  (`worktree.baseRef: "fresh"`), which cannot name another ref: an `upstream/*` branch for
  `/upstream-pr` is created from `upstream/main` with git directly.
  `worktree.symlinkDirectories` in `.claude/settings.json` gives each tree a real `.deps/`
  holding an `install` symlink to the main checkout's prefix, so `scripts/build-local.sh`
  works unchanged. If the main checkout has no `.deps/install`, there is nothing to link: run
  `scripts/build-appimage-local.sh --native` there once and make a new worktree. Build dirs
  (`build-local/`) are per-worktree.
- Remove through `ExitWorktree` or native cleanup.
- PRs target `main` (git habits: `~/.claude/rules/git-github.md`).

## GitHub

Conventions and procedures come from gdh-claude: `~/.claude/rules/git-github.md`,
`/gdh-github:file-issue`, `/gdh-github:close-issue`, `/gdh-github:open-pr`; this repo's facts for them are
in `.claude/gdh.toml`. Repo skills: `/sync-upstream`, `/upstream-pr`, `/release-notes`
(user-invoked). The fork policy is `.claude/rules/upstream.md`. There are no
`dev`/`preview`/`production` tiers: the merge to `main` is the deploy.

## External tools expected on PATH

`meson`, `ninja`, `pkg-config`, `gcc`, `python3`, `ffmpeg`, `ffprobe`, `v4l2-ctl`,
`arecord`/`amixer`, `mediamtx` (bundled into the AppImage by `scripts/fetch-mediamtx.sh`; on
PATH for macOS; not used on Windows, where `gui_mediamtx.c` is compiled out), `clangd` (the
`clangd-lsp` plugin; the root `.clangd` points it at `build-local/compile_commands.json`, so
build once before expecting diagnostics).
