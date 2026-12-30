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

## Testing

- The guard suite is the real test surface: `misrc_tools/test/ci_guard_tests.py`, 134
  checks in a Linux `--post-build` run (104 `--static-only`; 2026-12-30), several of
  which compile and run C harnesses in `misrc_tools/test/*_harness.c`. Meson has 84 `test()`
  targets (`thread_rtkit` skips without an rtkit bus) (`meson test -C build-local`; `gui_rf_preview` ~65 s and `gui_cvbs_baseband` ~100 s
  on wm); upstream's `gui_stats_layout` stubs the panel-name table and must keep the fork's
  `"Preview"` entry (last). `gui_rf_playback_start`, which aborted on wm in
  v1.2.8 and v1.2.9, passes since v1.3.1. The three v1.2.7
  failures (`gui_stats_layout`, `gui_rf_routes`, the old `gui_rf_playback_start` timeout) pass
  since v1.2.8, and `update_cli` accepts a `dev-…` version since upstream's 1e523a9.
- Two upstream meson tests carry fork adaptations, keep them on every sync:
  `gui_settings_paths_test.c` also includes `gui_settings_table.c`, shims upstream's file-local
  `find_value` over the table reader and uses `output_base_name` for the key-shadow check
  (`ingest_notes` is retired); `gui_record_paths_test.c` calls the fork's FLAC finalize and
  asserts the true STREAMINFO `total_samples` (8000), not upstream's kHz-scaled 8.
- `scripts/build-local.sh`/`.ps1` run `ci_guard_tests.py --static-only` before any build work
  and fail on a guard error (upstream v1.2.6, "local CI guard gate contract"). Upstream's HARD
  rule for an edit inside an optional-dep guard (`#if LIBFLAC_ENABLED` etc.): prove the TU
  translates with the macro off (`gcc -fsyntax-only -DLIBFLAC_ENABLED=0` with the flags from
  `build-local/compile_commands.json`); the guard's member checker is not that proof
  (`dev/ci_guard_local_build_gate.md`).
- `--smoke-test` after every build. `--rtsp-soak` is the acceptance test for anything that
  touches the capture path; run it and quote the numbers.
- Headless modes for automation (`misrc_gui --help`):
  `--headless-record <dir> [secs] [video] [raw] [cc]` (the fork's Simulated-device recorder;
  `--auto-record` until the v1.2.4 sync, renamed so upstream's flag of that name works),
  `--session-selftest`, `--capture-meta-selftest [keep_dir] [secs]` (both on scratch settings
  files; it also checks the recording verdict with an injected source loss, the uncovered-output
  refusal and the overwrite-prompt cancel), `--record-gate-selftest`, `--config <path>`
  (settings from a file; how the net-mode server/client tests are driven), `--device-list`,
  `--mediamtx-test`, `--preview-{probe,probe-stream,selftest,dump-frame,only,format,parent-pid}`,
  `--rtsp-{stream-test,fault-test,soak}`, `--video-{probe,tap-test,record-test,name-test,settings-test}`,
  `--video-record-test <dev> <out> [secs] [h264|ffv1] audio` (the dongle's audio as a FLAC track;
  ffprobes the MKV, fails unless the tracks start and end within a frame; `MISRC_USBREF_AUDIO`
  overrides the device; the codec takes `,chroma=420|422,crf=N,preset=P,keyint=N,interlace=auto|on|off`
  and the pixel format and profile are checked against them), `--video-timeline-selftest`,
  `--video-encode-selftest` (the encoder argv for a matrix of options; no device),
  `--audio-level-test <alsa-device|lavfi:graph> [secs]` (the dialog's audio level probe, an ffmpeg child on
  stderr; `[AUTO] level:` lines, exit 0 on a reading) and `--audio-level-selftest`,
  `--config <path> --net-serve [s]` (the net server with no window; needs the config's
  `net_mode` 1 and both `net_server_port` and `net_server_port_str`) and
  `--net-client-probe <host> <port> [s]` (mirror a server, print its settings as JSON).
  `misrc_tools/test/net_settings_e2e.sh build-local/misrc_gui 18080` runs the whole
  server-side protocol against the Simulated device on any host, no Xvfb needed.
- `--auto-connect` (upstream v1.2.1+) is automation but NOT headless: it requires `--config`,
  refuses to run without one, and drives the server's capture start or the client's connect
  with no click — with a window. Upstream's `misrc_tools/test/cxadc_remote_capture_ci.sh`
  drives a server/client pair through it; that script is not wired into meson or CI and is
  unproven here.
- Upstream's v1.2.4 local automation flags are windowed too: `--select-device <index|name>`
  (exits 1 on no match), `--auto-capture` (Local mode, no `--config` needed) and
  `--auto-record <secs>` (capture, settle 2 s, record, finalize, exit 0/1, `[AUTO]` lines on
  stderr). Without `--config` they run on the LIVE settings file; give them a scratch config
  with `overwrite_files` true, or the overwrite prompt stalls the cycle.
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
- Windows cxadc is not at parity (`dev/cxadc_win_lockstep_notes.md`, upstream v1.2.1+):
  `gui_cxadc_get_sample_rate_hz` returns false on Windows, so that path always assumes the
  40/20 clockgen baseline and never detects a stock 28.6 card. Since v1.2.7 (`4245e58`,
  direct WMI) Windows has its OWN 10-bit -> 8-bit fallback for a denied config write
  (PutInstance, non-admin): `cxadc_apply_tenbit_mode_card` takes the EACCES/EPERM branch on
  both platforms with platform-specific stderr/status text. Keep the two texts separate; the
  sysfs `chgrp` fix named on Linux does not exist on Windows. A native macOS CXADC backend
  (`input/gui_cxadc_macos.c`) is stock 8-bit only: the tenbit toggle refuses there.
- One producer per record ring (v1.2.4, `dev/prompt_cxadc_direct_native_raw_stream_readme.md`):
  a direct-RAW channel's `BUF_RECORD_A/B` is fed only by the CXADC capture-thread tap, and
  extraction skips it (the direct mask in `gui_extract_set_recording`). The tap gate latches
  the record decision once per RF iteration for both channels (c1b231b), and
  `gui_record_stop` disables the taps and waits them idle before `is_recording` clears.
  Guarded ("raw direct passthrough contract").
- Every C file includes the header of each libc function it calls itself, never through a
  platform-conditional transitive include: MSYS2 makes an implicit declaration a hard error,
  and `meson.build` now passes `-Werror=implicit-function-declaration` (and friends) on every
  platform. Guarded ("libc direct-include contract"), fork harnesses included.
- CXADC rates are measured (v1.2.4): GUI device enumeration briefly reads each card once per
  session (`MISRC_GUI_NO_CXADC_RATE_PROBE=1` opts out; a card another process holds is EBUSY
  and skipped), and capture start probes, then aligns, the cards it opened (`[CXADC]
  sync-start:` in the log) before the RF thread runs.

Fork-side:

- FLAC ≥ 1.5.0 is a hard floor in `misrc_tools/meson.build`. `flac_writer` emits STREAMINFO →
  SEEKTABLE → VORBIS_COMMENT → PADDING(4096) so post-capture tags are an in-place write (a 143 GB
  rewrite died at 71 GB once). The padding must stay both last (libFLAC's chain API, which
  `flac_writer_embed_tags` uses, only trims a trailing PADDING) and right after the VC block
  (the simple-iterator API only grows into the next block); the "FLAC STREAMINFO total_samples
  runtime" guard fails on any other order. STREAMINFO `total_samples` stays the true Hz-domain
  count, 0 past 2^36 (libFLAC wraps; ~28.6 min at 40 MSps). Upstream's finalize scales it to kHz,
  which truncates decodes in readers that trust it: `gui_record.c` is upstream's since v1.2.8,
  so on every sync keep the one GDH hunk in its `gui_record_finalize_flac_metadata` (the true
  count) and the CLI's in `misrc_capture.c`.
- RAW output follows upstream since the v1.2.4 sync (Reece's call, 2026-10-07): the name says
  what the file holds. A CXADC channel with FLAC off and resample off records through the
  direct tap, the card's own bytes: `.u8` (8-bit) / `.u16` (`tenbit`: 12 significant bits
  left-justified, unsigned, LE), byte-identical to `cat /dev/cxadcN`. Every other RAW path
  (MISRC, a resampled CX channel) is converted: signed `.s8` / `.s16`, and `.s16` is
  12-bit scale (int16 as-is), not full scale. The predicate is
  `gui_record_direct_channel_eligible`; it needs a running CXADC capture, so the load-time
  preview in the table always says `.s8`/`.s16` and `gui_record_apply_auto_names` renames at
  record start. The fork's unsigned converter (27c020f, 612c086) is retired; v1.2.3-gdh.2..9
  wrote unsigned left-justified data under `.u8`/`.u16` for MISRC and resampled captures too,
  and v1.2.3-gdh.1 a 12-bit-scale `.u16`. The toolkit reads only `.u8`/`.u16` today. Both
  auto-namers (`gui_record_apply_auto_names`, `gui_settings_refresh_auto_names` in the table)
  must agree; `--video-name-test` checks it for FLAC and converted RAW.
- Record path (since the v1.2.8 sync): UPSTREAM's `output/gui_record.c`, `gui_record_direct.*`,
  `gui_extract.c` record block and `gui_audio.c` WAV record. The fork's ordered FIFO
  (`gui_record_{fifo,sink,order_check}`, `--record-order-selftest`, docs/gdh-record-path.md)
  is retired: upstream's spill now keeps order itself (once bytes spill, newer bytes queue
  behind them). The fork's record features live in `output/gui_record_gdh.c`, which
  `gui_record.c` #includes after its log/naming helpers, reached through `gui_record_gdh_*`
  hook calls: preflight (reference video / captions probes, capture-metadata latch, spill dir)
  before any file opens; Video + Captions in the overwrite check (extra slots after upstream's
  RF + audio outputs, so `targets.paths + 2` stays the WAV slice); capture-metadata FLAC
  `initial_tags`; children started after the writer threads; sidecar at start and before the
  log closes; children finished before the FLAC finish; reference-video bytes in the disk guard.
  On a sync keep the hook calls and these GDH hunks in upstream's file: the spill directory is
  the LOCAL dir `gui_record_gdh_spill_dir()` resolved on the main thread (record_spill_dir,
  else the output folder if local, else `~/.cache/misrc_gui/spill`; upstream opens its spill
  in the output folder from the capture thread, and NFS output lost 2,909 blocks on Martin
  Luther 1953); the true STREAMINFO count; the pending-prompt API for the net server
  (`gui_record_pending_message` / `_resolve_pending`); the video/caption names in
  `gui_record_apply_auto_names`. Upstream's verdict lines are "Session complete" /
  "Recording incomplete" (input loss, drops and output errors all count).
  Tape-end is `level_autostop_enabled`, a separate
  switch. Since v1.2.0 it ends the recording, not the capture, and its trigger is a
  normalized 0.1-0.8 string; a legacy percent ("33") is migrated on load, so a rollback to
  v1.1.9-gdh.4 or older reads a saved "0.2" as 0.2 %.
- Recording locks (upstream v1.2.0, `dev/prompt_waveform_readout_bug.md`): `gui_app_cleanup` runs
  `gui_record_cleanup()` before `bufmgr_cleanup()` (the async finalize still drains
  `BUF_RECORD_A/B`); Disconnect and Space are refused while this machine records; the
  capture-mode toggle stays locked while a recording finalizes. Keep all three on every sync.
- Net mode (`misrc_gui/net/gui_net.c`): the fork's legacy SERVER is kept (Reece, 2026-12-01):
  `/settings`, `/set` (applied on the main thread through `gui_ui_apply_remote_setting`;
  HTTP threads read published copies), the client settings view, the buffer-manager write tap
  feeding `/rf` + `/baseband` (`server_write_tap`: every backend streams, audio pushed
  stamped with the RF position; upstream's `gui_net_tap_rf/audio` reach only the hsdaoh
  callback and are not called), `--net-serve` (cs0's unit) and `--net-client-probe`. Since the
  v1.2.9 sync (Reece, 2026-12-12) the fanout itself is UPSTREAM's `net/gui_net_fanout.c`
  (the fork's own fanout and `net_fanout_harness.c` are retired): a client that asks
  (`/rf?spool=1`) gets every byte late instead of being cut, its backlog spooling past
  128 MiB to anonymous files in `MISRC_NET_SPOOL_DIR` (default `~/.cache/MISRC/net-spool` on
  the SERVER, keeping 5 GiB free; `MISRC_NET_SPOOL_MAX_GB`, `MISRC_NET_SPOOL_KEEP_FREE_GB`,
  `MISRC_NET_RF_LIMIT_MBIT`), and `/baseband?rf=<id>` audio is paced by its RF. The CLIENT record model is upstream's: a legacy client records on
  THIS machine from the `/rf` feed, gaps possible (`net_client_record_local` and
  record-on-the-server are retired). Its Record start/stop is still queued and run by
  `gui_app_service_local_record_request()` after `gui_net_client_view_end()`, because during
  the UI pass a client's `app->settings` is the SERVER's copy (view swap in `misrc_gui.c`,
  held until `EndDrawing` because Clay draws text from pointers into it); code that runs off
  the main thread reads `capture_ab_swap_invert`, not a settings field. Upstream's client
  stream machinery (capture boundaries, `rf_stream_ended`, revocation on a /stats capture
  change, and since v1.2.9 its byte-count clean end) is in: each `/rf` and `/baseband` stream
  carries `X-MISRC-Capture-Id`, `-Stream-Id` and `-Stream-Offset` and ends after its
  capture's last byte (`net_fanout_end_capture`, called by `gui_net_end_capture` on every
  capture stop), and `/stats` carries `capture_boundaries`, the current `capture_id` and
  upstream's `rf/audio_ended_capture_{id,bytes}`. Fork rule (Reece,
  2026-12-02): a capture the server ended CLEANLY is not source loss on the client ("Session
  complete"); a network drop, a dead server, or a capture the server itself reports lost is
  "Recording incomplete". The server reports it in `/stats` (`ended_capture_id`,
  `ended_capture_lost`): lost when its source-loss count
  (`gui_record_source_loss_count`) moved during the capture or the stop was a failure stop
  (`gui_net_note_failed_stop()` before `gui_app_stop_capture` at the dropout/disk-guard/
  record-output stop and the device timeout, in `misrc_gui.c` and the headless loop),
  published BEFORE the fanouts end. GDH hunks in upstream code: the `ended_capture_lost` test
  in upstream's `client_stream_complete` (every byte arrived AND the server did not lose the
  capture), `!gui_net_client_capture_ended_clean(app)` (now upstream's `rf_stream_clean`) in
  `gui_record_check_source_tracking`, and the two `gui_net_note_failed_stop()` calls in
  `misrc_gui.c` (guard "net capture boundaries"). The `/rf` stream is 4 bytes per sample
  pair (160 MB/s at 40 MSps; 1 GbE carries ~117 MB/s, which is what the spool is for). The server applies
  `/device` before `/start` in one poll (5a92062), and `/stats` takes `rec_pending` from the
  published snapshot (44c9f10).
- Monitor & Remote (upstream v1.2.7): net_mode 4 is the M-Client, a separate MISRC-M/2
  protocol served on the SAME listener as the legacy server (`/monitor/*` is routed to
  `gui_monitor_server_handle_request`; mode 3 loads as 1). `gui_net_is_client()` is true for
  an M-Client too, so: the fork's legacy-client-only paths (settings proxy, `/settings`
  mirror, peer readouts, local `/rf` recording) test `net_mode == GUI_NET_MODE_CLIENT`
  (`gui_ui_legacy_client`, `gui_app_client_records_here`), and `gui_app_effective_recording`
  / `gui_app_control_capturing` read the MISRC-M/2 peer state in mode 4. Mode changes run on
  the main thread (232e064): `gui_net_request_apply_mode` calls upstream's transition body
  synchronously; never put it back on a worker (server snapshot publish, client view swap).
  M-Client Local Save works again since v1.2.8 (upstream's record path serves `mls_proxy_*`;
  the 0fc6c63 refusal is gone), but the fork's reference video, captions and sidecar still
  land on the server's disk. The hsdaoh callback feeds the Opus monitor tap directly (the fork removed `gui_net_tap_audio`);
  the legacy `/rf` + `/baseband` feed stays on the buffer-manager write tap into upstream's
  fanout, whose `on_stats` callbacks feed the `rf/audio_fanout_*` `/stats` telemetry.
- Self-update (upstream v1.2.7 `gui_updater.c`): GDH builds check and open the releases page
  but `gui_updater_install_asset` refuses any non-loopback asset (a0d70f0, guard "no
  self-install over a GDH build"); the loopback exception exists only for upstream's
  `update_cli` test. CI is the only installer on GDH hosts.
- AppImage container build: `APPIMAGE_BUILD_IMAGE=misrc-appimage-build:22.04
  scripts/build-appimage-local.sh` — stock `ubuntu:22.04` fails at `meson setup` (apt libFLAC
  1.3.3). The image is in `~/misrc-appimage-build/`, outside the repo. The container runs as
  root on a host-owned mount; a failed run can leave `.deps`, `.tmp`, `.ci-artifacts` root-owned.
- USB reference audio (2026-11-17, `docs/superpowers/specs/2026-11-17-usbref-audio-design.md`):
  the reference-video ffmpeg opens the dongle's ALSA card itself as
  `dsnoop:CARD=<id>,DEV=0,FORMAT=S16_LE,RATE=48000` (shared with the RTSP stream; never
  ALSA in the GUI process). Both tracks are timed by ARRIVAL: frames by their V4L2 kernel
  stamps (em28xx stamps the frame's END) onto a fixed-rate timeline with repeat/skip, audio
  by ffmpeg's ALSA stamps with `-copyts -itsoffset` + `aresample=async`. ffmpeg's scheduler
  pauses an input >= 100 ms ahead of the slowest stream and a sound card cannot pause: H.264
  with audio needs `-tune zerolatency` (guarded, "USB reference audio contract"). With both
  jacks wired to the camcorder, the StarTech's composite input carried no picture (mean luma
  18 vs 118 on S-Video, 2026-11-17): select the jack that has one before measuring anything.
  The encode is settings, set in the dialog's Recording codec window (`usbref_codec`,
  `usbref_h264_chroma`/`usbref_ffv1_chroma`, `usbref_h264_crf`/`_preset`/`_keyint`,
  `usbref_interlace`; `gui_video_encode_opts_from_settings`). Defaults: H.264 4:2:0 High,
  CRF 18 veryfast, keyframe 25, FFV1 4:2:2; a 4:2:0 conversion halves chroma per field
  (`scale=interl=1`) on an SD or interlaced source. An interlaced recording is also coded and
  marked as such, 4:2:2 and FFV1 included: `-flags:v +ildct+ilme` for libx264 and `setfield`
  for the frames, top field first (em28xx starts every frame on the top field; five of five
  tapes). Until 2026-12-30 every reference video was marked progressive. Keep H.264 at 4:2:0
  by default: as High 4:2:2 it played as audio over an empty window in VLC (VDPAU, no GPU
  decodes H.264 4:2:2, no software fallback) while ffprobe and ffmpeg decoded it fine. Check
  playback in a hardware-decoding player, not only ffprobe (guard "USB reference encode
  options").
- Dongle nodes (2026-12-30): em28xx suspends the WHOLE dongle when the last file on ONE of its
  nodes closes, even while the other node streams (mainline too). A captions check that opened
  and closed `/dev/vbi0` therefore stopped the picture, and a capture recorded an empty
  reference video. Whoever streams holds all of the dongle's nodes through
  `input/gui_dongle_hold.c`: opened before the stream, closed after it (the preview in
  `gui_preview_connect`/`preview_release_device`, captions in `gui_record_gdh.c`; guards "dongle
  hold wiring" and "dongle hold runtime"). Another program that opens and closes a node is
  harmless while a hold is up; with none, one `cat`/`v4l2-ctl` on the idle node stops the
  stream. An empty or short (> 5 s) reference video is an ERROR line in the capture log.
- Child processes: one thread reaps each child, and `kill`/`waitpid` take a local copy of the pid,
  never the shared field, because 0 means the whole process group. GNOME launches every app in
  gnome-shell's group, so a `kill(0, SIGTERM)` from the caption stop ended the desktop session
  and cut the FLAC files short (2026-12-29; guard "closed-caption stop reaps on one thread").
- mediamtx ports are canonical+100 (RTSP 8654, path `misrc-preview`). They were chosen to stay
  clear of capture-node's instances; capture-node is retired and the ports stay, so nothing
  that bookmarked them moves.
- Settings live in one descriptor table (`misrc_gui/core/gui_settings_table.c`); the struct is
  in `gui_settings.h` so the table compiles without raylib. A new field needs a default and a
  `GS_*` row, with `GS_CLIENT_LOCAL` if it describes the machine rather than the capture; the
  "every settings field is in the table" guard fails otherwise, and the v1.1.8 key list in the
  suite must never lose a key (rollback loads the new file in the old build). Upstream still
  adds fields to its hand-written struct in `gui_app.h` and its load/save in
  `gui_settings.c`: on a sync take the fork's side of `gui_app.h`'s struct and of
  `gui_settings.c`'s load/save/defaults, and port each field into `gui_settings.h`, a
  default, and a row APPENDED to the table (row order is the file's write order and the
  round-trip harness compares positionally). `gui_settings.c`'s path helpers, settings/desktop
  path lookup and pickers follow upstream since v1.2.6 (UTF-8 file I/O, XDG user-dirs,
  `SHGetKnownFolderPath`): resolve those hunks toward upstream.
- Settings file format 2 (upstream v1.2.6, adopted 2026-10-21): the file's first key is
  `"settings_format_version": 2` (not a table row) and every string is JSON-escaped; the loader
  decodes escapes only when that marker is >= 2, so a format-1 file keeps Windows backslashes
  literal, and on Windows a format-1 string that is not UTF-8 is migrated from the ANSI
  codepage. A string that does not fit its field loads EMPTY, never a prefix, and an oversized
  `output_base_name` also clears `output_path` (Reece's call: upstream's rule). Paths
  (`output_path`, `playback_file_a/b`, `playback_audio_file`) are `FILE_PATH_MAX` (4096) and the
  file cap is 256 KiB. A rollback build reads a format-2 file raw: escaped backslashes double
  (win0's paths), everything else is unchanged.
- UI scale: `ui_zoom_percent` (50-200) is relative to the desktop's scale; effective =
  desktop × zoom (50-400), applied only through `gui_ui_apply_ui_scale`. `ui_scale_percent`
  is a rollback mirror written on the old 75-300 grid and never read back; nothing may set
  `ui_scale_auto = false` on a zoom (guard "UI zoom is relative to the desktop"). Both windows
  call `SetMouseCursor(MOUSE_CURSOR_ARROW)` once, or XWayland shows its 1x root cursor.
  Native Wayland (the default on wm since 2026-10-02): since 2026-12-06 the MAIN window
  (`gui_ui_request_native_scale()` before `gui_ui_prepare_window_platform()`) takes GLFW's
  scaled framebuffer, so raylib's screen and render are physical pixels and the app scales
  itself, as on X11 HiDPI. With an unscaled framebuffer GLFW 3.4 stops tracking the output
  scale and mutter stretched a 1x buffer (soft text at 1.25x). raylib 6.0's
  `GetWindowScaleDPI()` is 1.0 without FLAG_WINDOW_HIGHDPI, so the scale comes from
  `gui_ui_get_content_scale()` (GLFW directly, on Wayland). A compositor scale is applied
  exactly (1.25 -> 125%), and only the DPI estimate snaps to the 10% grid. On Wayland the cursor
  arrives in logical units (`gui_ui_sync_input_scale()` sets the mouse scale every frame) and
  `SetWindowSize`/`SetWindowMinSize` take logical units (divide by `gui_ui_window_unit_scale()`).
  The USB preview window keeps the logical framebuffer the compositor scales. Detection never
  calls `GetCurrentMonitor()` on Wayland (a failed window-position query, i.e. a GLFW warning
  every frame). A headless `mutter --headless --virtual-monitor` session proves startup
  detection, but its frame clock stops after a monitor reconfiguration (vsync then blocks
  the loop), so live monitor-to-monitor following needs a real desktop. Synthetic X events (XSendEvent) do not reach the
  GUI on wm; to see a dialog in a scratch `--config` instance, open it at startup in a
  throwaway local edit, launch with `MISRC_GUI_PLATFORM=x11` and grab the window with
  python-xlib `get_image`.
- Headless modes that call `gui_settings_load`/`save` without `--config` hit the LIVE settings
  file of whoever runs them: `--headless-record` saves defaults before the override applies, and
  `--video-settings-test` rewrote it with probe values until it got a scratch path. On wm that
  file is the running server's; never run those bare on a host with a live GUI.
- FLAC defaults are level 8 since the v1.2.1 sync (upstream's `c4bb577`) and threads
  min(8, cores) since v1.2.2 (`fa141e2`, 0 = auto if detection fails), both ported into
  `gui_settings_table.c` because the fork's defaults live in the table, not in
  `gui_settings.c`. The table declares `get_num_cores` extern (the CLI lib defines it); the
  round-trip harness stubs it to 8. Only new settings files get them, so an install that
  already saved `flac_threads` 0 keeps 0 — and upstream's startup popup then fires once per
  launch on an attended GUI until someone raises it (v1.2.2 adds a sibling popup for a saved
  level 1-3; since v1.2.3 neither fires while `use_flac` is off). Both popups live in the render loop, so no headless
  mode can reach it: `--net-serve`, `--headless-record` and the preview/video/rtsp modes all
  return before `InitWindow`, which is why cs0's `--config ... --net-serve` unit is unaffected.

- Capture metadata (what a capture is OF: the toolkit's asset ids, client, title, label,
  format, notes, operator) lives in `core/gui_capture_meta.c`, OUTSIDE `gui_settings_t`: never
  saved, never sent to or taken from a net peer. A `--session` asset links it read-only; unlinked
  the operator types per-run values in `ui/gui_capture_meta_panel.c`. `gui_record.c` snapshots
  it at record start into the log block (`Capture metadata <key>: <value>`), the
  `{base}_{dateTag}_capture_meta.json` sidecar (same stem as the log, atomic, rewritten at
  finalize) and the RF FLAC tags. One descriptor table drives all of them; its order is pinned
  by the "capture metadata contract" guard. Since the v1.2.8 sync upstream's Ingest metadata
  is back BESIDE it, independent (Reece, 2026-12-01): nine saved `ingest_*` settings (table rows,
  capture-side, synced to M-Client peers), upstream's `render_metadata_window` on its own
  toolbar "Ingest" button, and its "Ingest metadata <key>:" log block; the capture-metadata
  block follows it. Ingest goes to the log only; capture metadata to the log, sidecar and FLAC
  tags. Planned (PR B, after a toolkit PR that reads both names): rename capture metadata to
  "Asset" everywhere, on-disk names included, and add "Copy to Ingest".
- `common/flac_writer.c`'s `initial_tags` hunk (tags appended to the VORBIS_COMMENT block at
  encoder init, so a crash keeps the asset link) is fork-only: keep it on every upstream sync,
  together with the finalize rule above. The block order and the 4096 padding must not change.
- UI text measure and draw go through upstream's `ui/gui_font.c` since v1.2.6
  (`gui_font_measure_text_n` in `Raylib_MeasureText`, `gui_font_draw_text`): it decodes UTF-8,
  which retired the fork's own measure fix, and loads glyphs the embedded fonts lack
  (codepoints 32-287) on demand from system fonts (`fc-match` on Linux). That an em dash
  (U+2014) now draws on wm is not verified; until it is, keep UI strings to Latin-1 and the
  middle dot (U+00B7).
- Upstream v1.2.6 HARD rules (mirrored from `dev/`; read the note before touching the area):
  - Extraction never waits on the RF preview: `BUF_DISPLAY` is zero-wait and the preview
    worker's enqueue never blocks (`dev/rf_preview_README.md`). `bufmgr_write_end` runs
    upstream's `rf_write_observer` before the bytes are visible and the fork's write tap after
    the signal; neither may ever wait.
  - Every FLAC/RAW record output file gets the 8 MB stdio buffer right after its open
    (`gui_record_set_output_buffer`); any change to record-open keeps it
    (`dev/output_stdio_buffer_and_rf_rate_provisions.md`). Since v1.2.9 it is a real per-channel
    buffer (glibc ignores `setvbuf`'s size with a NULL buffer, so Linux wrote 4 KB).
  - A headless dump verifies the GUI only if it reads the final GUI-consumed buffer; every
    pixel-format conversion to the texture is code under test and its contract (e.g.
    `cvbs_blit_rgb24_to_color` + `gui_cvbs_test.c`) changes in the same commit
    (`dev/gui_output_verification_rules.md`).
  - `gui_ui.c` is the only `GetMousePosition` call site; drag-and-drop uses
    `gui_ui_get_mouse_position()` (`dev/playback_drag_drop_audio.md`). `gui_playback.c`
    harnesses link `test/gui_playback_audio_stub.c`: a new `gui_audio` dependency from
    `gui_playback.c` extends the stub.
  - Windows modal move/resize frames (`app_modal_frame`) never poll events, and there is one
    layout build (`app_build_render_commands`) for both paths
    (`dev/windows_modal_resize_render.md`). The modal frame runs outside the net-client view
    swap, so on a Windows client it draws this machine's settings for the drag.
- CXADC gain (v1.3.1 sync): upstream's sidebar Gain / 6dB rows (`gui_ui_cxadc_gain_click`)
  replaced the fork's stepper. Fork hunks kept there: the red tint above level 10, a capture-log
  line for a change during a recording, and the read-back check in `gui_cxadc_set_level`. The
  saved picks (`cxadc_level_a/b`, `cxadc_sixdb_a/b`, -1 = leave the driver's value) are
  client-local: the rows act on THIS machine's cards, on a net client too (Reece, 2026-12-23).
- Stop callout (upstream v1.3.1, `docs/STOP_CALLOUT.md`): every recording stop is announced with a
  reason on `127.0.0.1:28092` (`MISRC_STOP_CALLOUT_PORT`; 0 = off, use it in tests), and "Follow
  external stop" (`stop_callout_follow`, off) obeys other apps. A new stop site passes its reason:
  `gui_app_stop_recording_for`, or `gui_record_set_next_stop_reason` before a capture stop. In a
  failure stop keep `gui_net_note_failed_stop()` directly above `gui_app_stop_capture` (guarded).
  `--net-serve` polls `misrc_poll_stop_callout` as the windowed loop does.
- Linux launch (v1.3.1 sync): upstream exits 1 without an X server; the fork asks
  `gui_ui_launch_needs_x11()` first, so native Wayland needs none. After that the GUI runs in a
  forked child of the GPU-rescue supervisor: a window's `_NET_WM_PID` is the child's pid.
- `scripts/build-local.sh` on macOS downloads and builds upstream's CXADC client library;
  `MISRC_SKIP_CXADC_CLIENT=1` (set in the deploy workflow: air0 has no CX card) skips it. Guarded.
- Upstream v1.3.1 rules (mirrored from `dev/`; read the note before touching the area):
  - Never spin bare on `panel_config_lock` on the UI thread: use `gui_panel_config_lock()`
    (`dev/dev_notes_README.md`; the holder can be waiting for a call queued to this thread).
  - `threading.h` opens sysfs through `common/file_utils.c`: every harness, meson test or guard
    that includes it links that file.
  - CVBS decoder: what is kept between lines is keyed on what a field commits, never on the
    measured rate; "Levels: Fixed" holds what settled fields agree on, never the start of a
    stream (`dev/cvbs_decoder_realtime_sync_rules.md`, rules 10 and 11).
  - A kept playback slot's saved file never vetoes a drop (`dev/playback_drag_drop_audio.md`).
  - Windows: `common/utf8_argv.c` frees argv by index at exit; never replace or move an entry
    (`dev/dev_notes_README.md`).
  - The Magewell files (`third_party/mwadc`, `gui_mwadc*`, `gui_ui_mwadc*`) are upstream's: never
    edit them here. win0 builds without the DLL, Linux gets the simulator only.
  - `--simulate-device <kind>` runs a device's real backend on synthetic samples (`cxadc`,
    `cxadc-clockgen`, `magewell`, ...): use it for UI checks without hardware.
- Upstream v1.2.9 HARD rules (`dev/output_stdio_buffer_and_rf_rate_provisions.md`, 2026-12-04;
  read it before touching ANY capture, record, output, resampler or worker rate/buffer path):
  - FLAC output queue (`flac_writer_config_t.async_output_bytes`): a writer thread of its own
    writes the encoder's output in 8 MB chunks, sized by `gui_record_output_queue_bytes()`
    (desktops memory budget / 16, low-power systems / 4, 64 MB-1 GB, capped by RAM); off for
    M-Client Local Save and `misrc_capture`. It absorbs stalls, not a throughput shortfall.
    The fork's `flac_writer_get_last_write_errno` is fed from both the direct and the queued
    path, and its STREAMINFO / tag rewrites run after `flac_writer_finish` drained the queue.
  - Core policy (`common/threading.h`): desktops keep the WHOLE process to half the fast
    cluster's cores, at least 4 (wm: 10 of 20 threads, `[THREAD] Core set:` at start);
    low-power systems use every core. `MISRC_CPU_CORES=<n>` overrides, `0` turns it off.
    Capture threads get their nice through rtkit when `setpriority()` is refused, never the UI
    thread; the fork's rlimit clamp (`thrd_set_nice_clamped`, RTPRIO clamp) runs first.
  - Quad layout (2x2) and Quad Full: walk a channel's panels with `panel_slot_count` /
    `panel_slot_view` / `panel_slot_state`, never left/right alone. The fork's per-pane source
    covers the top pair only (`panel_slot_render_channel`, `process_config_panels(config, row,
    ...)`); the bottom row reads its own channel and has no pane menu. Pop-out slot ids 4-7
    are the bottom row in `popout_windows`.
- Upstream v1.2.8 HARD rules (mirrored from `dev/`; read the note before touching the area):
  - User-facing sub-docs live in `docs/`; the repo root keeps only README, CONTRIBUTING,
    INSTALLATION, TECHNICAL, UPDATE and LICENSE*; `docs/README.md` indexes the folder and gains
    a row with every new document (`dev/docs_folder_rules.md`, guard "docs folder layout
    contract"). The fork's own notes stay `docs/gdh-*`.
  - Never use whole-process `chrt` SCHED_FIFO (`dev/dev_notes_README.md`, 2026-11-29: the app
    never syncs); per-thread priority is the model (the fork's rlimit clamp).
  - If vhs-decode's `-L` default or tbc-tools' `tbc_cvbs_conversion.h` changes,
    `RF_SCOPES_TBC_LEVEL_ADJUST` must follow (`dev/rf_preview_README.md`).
  - The self-contained-deps rule below has an exception since v1.2.8: liba52 and rtl-sdr are
    fetched at build time, SHA-256-pinned with patches in `third_party/` (accepted by Reece).
- Upstream v1.2.7 HARD rules (mirrored from `dev/*_rules.md`; read the note before touching
  the area). Where a rule names harrypm's sign-off, it binds anything bound for his repo; on
  the fork the sign-off is Reece's:
  - Every user-interactable GUI element lands with an automation trigger (a CLI flag and/or a
    `--config` key) in the same change; flags fail fast on an unknown value (print the accepted
    values, exit nonzero), log `[AUTO]` lines, change something a test can observe, and apply
    after the settings load with flag > `--config` > default (`gui_automation_flags_rules.md`).
  - A mode's default configuration applies only while that mode is active and is cleared on
    exit; user picks (`signal_user_picked`) are never overwritten. Non-test panels keep the
    stock trigger (off, rising, level 0) (`gui_signal_default_rules.md`).
  - A visible container sizes to its content (padding*2 + children + gaps, derived at the use
    site, never a fixed constant); the tier-fit width uses the same expression as the render;
    check a border fix at more than one size tier (`gui_uniform_border_rules.md`).
  - No UX change (what the user sees or clicks) without the owner's sign-off first; never
    bundle a layout change into a functional change; an agent never "improves" the UI on its
    own initiative (`gui_ux_change_approval_rules.md`).
  - Root `README.md` is hands-off without an explicit instruction for that edit; upstream PRs
    never carry the fork's README hunks (`readme_hands_off_rules.md`).
  - Every hard build dependency is vendored and pinned under `third_party/` with a
    `VENDOR.md` (now hsdaoh, opus, openh264); no build-time downloads of new dependency
    source; a dependency or `scripts/build-*` deps-flow change is its own reviewed commit; an
    agent never downloads, sudo-installs or substitutes a missing dependency -- report it and
    stop (`self_contained_deps_rules.md`). `check-build-deps.sh` only checks. libzstd is now a
    hard system dependency; FFmpeg (`modern_monitor_codecs`, auto) is optional.
  - A push is not done until the CI run it triggers is green; never report it done from
    local results, never start new work on a red main (`dev/ci_guard_local_build_gate.md`).
  - macOS: the app relaunches itself elevated for MS2130, and an elevated window never
    receives Finder drag-and-drop (an OS limit; no `[PLAYBACK] Drop delivered:` line). Use the
    positional playback-file arguments there (`dev/playback_drag_drop_audio.md`).
- v1.2.6 behaviour now on the fork: Space in Playback mode pauses/resumes (live capture keeps
  start/stop, refused while recording); record start refuses a missing output directory,
  duplicate or invalid output names, and a name that would not fit (the auto-namers refuse
  rather than truncate); the overwrite prompt lists every enabled output including audio,
  reference video and captions (`gui_record_check_output_paths`).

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
`/github:file-issue`, `/github:close-issue`, `/github:open-pr`; this repo's facts for them are
in `.claude/gdh.toml`. Repo skills: `/sync-upstream`, `/upstream-pr`, `/release-notes`
(user-invoked). The fork policy is `.claude/rules/upstream.md`. There are no
`dev`/`preview`/`production` tiers: the merge to `main` is the deploy.

## External tools expected on PATH

`meson`, `ninja`, `pkg-config`, `gcc`, `python3`, `ffmpeg`, `ffprobe`, `v4l2-ctl`,
`arecord`/`amixer`, `mediamtx` (bundled into the AppImage by `scripts/fetch-mediamtx.sh`; on
PATH for macOS; not used on Windows, where `gui_mediamtx.c` is compiled out), `clangd` (the
`clangd-lsp` plugin; the root `.clangd` points it at `build-local/compile_commands.json`, so
build once before expecting diagnostics).
