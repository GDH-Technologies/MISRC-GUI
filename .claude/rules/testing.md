---
paths:
  - "misrc_tools/**"
  - "scripts/build-local.*"
---

# Testing: the guard suite, meson tests and automation modes

Counts and known states of the suites, the fork's test adaptations, and every headless and
automation mode.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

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
