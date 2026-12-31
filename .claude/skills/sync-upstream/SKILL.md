---
name: sync-upstream
description: MISRC-GUI's repo profile for the generic sync-fork procedure. Merges harrypm/MISRC-GUI (a release tag or upstream/main) into the GDH fork on a dated chore branch, with this repo's preflight flags, invariants, build/test commands, and how the fork's version tag is minted and checked. Use weekly and before any upstream PR.
when_to_use: Use when asked to sync, merge, pull or update to an upstream release; when `git log origin/main..upstream/main` is non-empty; and always before /upstream-pr so the cherry-picks apply to a base the fork already carries.
allowed-tools:
  - Bash(git fetch *)
  - Bash(git log *)
  - Bash(git diff *)
  - Bash(git merge *)
  - Bash(git status *)
  - Bash(git show *)
  - Bash(git ls-remote *)
  - Bash(gdh-sync-preflight *)
  - Bash(scripts/build-local.sh *)
  - Bash(python3 misrc_tools/test/ci_guard_tests.py *)
  - Bash(meson test *)
  - Bash(bash misrc_tools/test/net_settings_e2e.sh *)
  - Bash(build-local/misrc_gui --smoke-test)
  - mcp__plugin_github_github__create_pull_request
---

# MISRC-GUI: syncing with harrypm/MISRC-GUI

The procedure is the generic **sync-fork** skill (`/gdh-skills:sync-fork`, from gdh-claude):
load it and follow it. This file is the repo profile it asks for.

## Profile

| Field | MISRC-GUI |
| --- | --- |
| Remotes | `origin` = `gdh` = GDH-Technologies/MISRC-GUI (the fork); `upstream` = harrypm/MISRC-GUI |
| Base | `origin/main` |
| Default target | harrypm's newest release (`git ls-remote --tags upstream`). Use `upstream/main` when asked. If `upstream/main` is past the tag, ask which |
| Worktree | `EnterWorktree` name `merge-upstream-YYYY-MM-DD`: native creation bases it on `origin/main` (`worktree.baseRef: "fresh"`) and links `.deps/install` (`worktree.symlinkDirectories`). Check `git status --short --branch`, `git merge-base --is-ancestor origin/main HEAD`, and `ls .deps` |
| Upstream-owned | `.github/workflows/build.yml`, `misrc_tools/misrc_gui/dev/prompt_*`, `third_party/`, `misrc_tools/git-version.sh` |
| Fork-only | `.claude/rules/upstream.md`. A conflict in one of these paths is a leak |
| Agent files | A new upstream always or never rule is mirrored into `.claude/rules/`, in the sync PR: the rule for the area its code is in (`.claude/CLAUDE.md`, "Rules by area"), else `upstream-hard-rules.md`. The five standing capture constraints stay in `.claude/CLAUDE.md` |
| PR | `/gdh-github:open-pr`, kind **fork-only**. Follow-on commits are labelled upstream-bound or fork-only one by one |

Preflight:

```bash
gdh-sync-preflight --base origin/main --target <ref> --upstream upstream \
  --watch 'misrc_tools/misrc_gui/dev/*' --watch 'misrc_tools/meson.build' \
  --watch '.github/*' --watch 'misrc_tools/test/*' --watch 'scripts/*' \
  --invariant 'misrc_tools/misrc_gui/input/gui_capture.c' --invariant 'misrc_tools/misrc_gui/net/*' \
  --invariant 'misrc_tools/misrc_gui/core/gui_app.h' --invariant 'misrc_tools/misrc_gui/core/gui_settings*' \
  --invariant 'misrc_tools/misrc_gui/core/misrc_gui.c' --invariant 'misrc_tools/misrc_gui/output/gui_record.c' \
  --invariant 'misrc_tools/common/flac_writer.c' --invariant 'misrc_tools/test/gui_stats_layout_harness.c' \
  --fork-only '.claude/*' --fork-only '.clangd' --fork-only '.github/workflows/selfhosted-deploy.yml' \
  --fork-only 'docs/gdh-*' --fork-only 'docs/superpowers/*' --fork-only 'scripts/fetch-mediamtx.sh' --fork-only 'scripts/gdh-host/*' --fork-only 'scripts/gdh-ci/*' \
  --fork-only 'misrc_tools/misrc_gui/streaming/*' --fork-only 'misrc_tools/misrc_gui/input/gui_preview_v4l2.c' \
  --fork-only 'misrc_tools/misrc_gui/output/gui_video_record.*' --fork-only 'misrc_tools/misrc_gui/visualization/gui_preview_panel.*'
```

## Invariants: upstream first, and the few places the fork's side wins

Since the v1.2.8 sync (Reece, 2026-12-01) the default is **upstream's side** wherever upstream
has an equivalent. Resolve each conflict BLOCK toward upstream unless it is one of the kept
fork features below; fork hunks that merge cleanly stay. Do not re-defend a retired divergence
(the ordered record FIFO, the grow-only ring counters, the CXADC RF B live toggle, client
records on the server, the pre-adopted WAV API, the Local Save refusal) without asking Reece.

Kept fork features (their conflicts resolve toward the fork, then re-check against upstream):

- **Settings descriptor table.** The fork's net server is built on it, so on `gui_app.h` and
  `gui_settings.c` take the fork's side of the struct and the load/save/defaults, and port
  every new upstream field: add it to `gui_settings.h`, give it a default, and APPEND a row to
  `gui_settings_table.c` (row order is write order). `GS_LOCAL` if the field describes this
  machine, and add it to the guard's `SETTINGS_CLIENT_LOCAL_KEYS`. Diff upstream's
  `gui_settings_init_defaults`, `sanitize_tag` and `gui_settings_refresh_auto_names` across
  the range for changed defaults: a taken fork side drops them silently (FLAC 8/8 in v1.2.1,
  `rtlsdr_gain_mode` 1 / `rtlsdr_agc` false in v1.2.8). Ranged ints use `GS_RANGE_HOOK`
  (non-integers keep the default, as upstream's `gui_settings_paths_test` checks). Path
  helpers and pickers resolve toward upstream. The nine `ingest_*` keys are rows again.
- **Net server** (`gui_net.c`): keep the fork's `/settings`, `/set` on the main thread, the
  client settings view, the published snapshot (before the listener starts), the
  buffer-manager write tap (`server_write_tap`) feeding `/rf` + `/baseband` from every backend, `--net-serve`,
  `--net-client-probe`, `/device` before `/start` (5a92062). Take upstream's client side:
  the client record model (records locally; queued through
  `gui_app_service_local_record_request` because of the view swap), capture boundaries,
  `rf_stream_ended`, stream revocation, the monitor transport, and (since v1.2.9) upstream's
  `net/gui_net_fanout.c` with its spool, RF pacing and byte-count clean end. Drop upstream's
  `gui_net_tap_rf/audio` calls and its `server_capture_tap_*`; the fork's write tap pushes
  into upstream's fanout (`net_fanout_push`, audio `net_fanout_push_stamped` at the RF write
  position) and the fork's `gui_net_end_capture` publishes `ended_capture_id/_lost` BEFORE
  `net_fanout_end_capture`. Keep the GDH clean-end hunks in upstream's client code: the
  `ended_capture_lost` test after the byte check in `client_stream_complete`,
  `gui_net_client_capture_ended_clean` returning `rf_stream_clean`,
  `!gui_net_client_capture_ended_clean(app)` in
  `gui_record_check_source_tracking`, and `gui_net_note_failed_stop()` before
  `gui_app_stop_capture` at `misrc_gui.c`'s dropout stop and device timeout (a clean server
  stop is "Session complete" on the client, a server-side failure is not; guard "net capture
  boundaries"). Seams to re-check after resolving: a fork function
  whose closing brace was the shared one (add it back), and upstream code that reads values
  the fork's `client_apply_stats` parses (read them back from the atomics).
- **Record path**: upstream's `gui_record.c` + the fork's `gui_record_gdh.c` (#included).
  Keep the `gui_record_gdh_*` hook calls and the GDH hunks: the LOCAL spill dir in the spill
  open, the true STREAMINFO count in `gui_record_finalize_flac_metadata`, Video + Captions in
  `gui_record_check_output_paths` (extra slots after the WAV slice), the pending-prompt API,
  the video/caption names in `gui_record_apply_auto_names`, the video bytes in the disk guard.
  `common/flac_writer.c` keeps `initial_tags` / `finalize_streaminfo` / `embed_tags` /
  `samples_committed` and the worker-priority wrapper. Upstream's test
  `gui_record_paths_test.c` keeps the fork's `total_samples == 8000`, defines
  `GUI_RECORD_GDH_NO_HEADLESS` and links `test/gui_record_gdh_stub.c`.
- **Panels**: the fork's Preview view is LAST in the picker (`panel_view_menu_order`) and
  after upstream's ids in the enum; `gui_panel.c`, `panel_registry.c` `s_prof_names` and the
  stats harness list it last. Per-pane source (`left_source`/`right_source`) is threaded
  through upstream's pop-out slot rendering (`render_single_panel(app, row, side, data_ch, ...)`).
- **Metadata**: upstream's Ingest window/keys/log block AND the fork's capture metadata
  (renamed "Asset" in PR B). Both log blocks are written; they never read each other.
- **Kept small hunks in upstream code**: priority clamp + I/O priority (`threading.h`, the
  extraction/audio/writer threads, display/playback at ABOVE), `capture_ab_swap_invert` for
  off-main-thread swap reads, the CLI's true FLAC count (`misrc_capture.c`), the updater's
  refusal of non-loopback assets, the UI-scale fix (no `to_logical_w` division inside
  `rlScalef`; upstream re-adds it in new overlay code every release), the window
  class/Wayland setup, the UI zoom (`ui_zoom_percent`).
- **`ci_guard_tests.py`**: upstream's checks first, then the fork's. A fork guard that reads
  `gui_record.c` goes through `read_record_c()` (both record files).
- **`build-deps-unix.sh`**: keep the fork's lib64 hsdaoh probe and `RAY_PLATFORM_ARGS`
  (Wayland + X11) and add upstream's new deps (rtl-sdr since v1.2.8).

## Verification (quote every number)

```bash
scripts/build-local.sh --clean                                   # build + --smoke-test
python3 misrc_tools/test/ci_guard_tests.py --post-build --gui-path build-local/misrc_gui   # 131 PASS since v1.3.1 (103 static)
meson test -C build-local                                         # 84 targets since v1.3.1, 83 OK (thread_rtkit skips without rtkit)
build-local/misrc_gui --capture-meta-selftest                     # capture metadata, sidecar, verdict, prompt cancel (scratch dirs)
build-local/misrc_gui --config <scratch.json> --headless-record <dir> 4 [novideo raw]   # FLAC/RAW, true STREAMINFO count, both log blocks
bash misrc_tools/test/net_settings_e2e.sh build-local/misrc_gui <free port>  # 39 PASS (v1.2.9 and v1.3.1), from the worktree root
build-local/misrc_gui --video-name-test                           # both auto-namers agree, FLAC and RAW
```

On wm, `build-local.sh` and `meson test` compile with no `-j` (ninja's `-j22`), which the
box's build rule forbids. Run the script's `meson setup` step, then `ninja -j8 -C build-local`
(all targets) and `meson test -C build-local --no-rebuild`.

Then run the `dev-notes-auditor` agent, then the `capture-path-verifier` agent
(`--rtsp-soak`, RF and monitor audio as separate checks). When a check fails, run it
against the pre-merge binary first:
- the installed `~/.local/bin/misrc_gui`; or
- the merge-base built in the scratchpad: `git archive <sha>`, unpack it, then
  `PKG_CONFIG_PATH="$(git rev-parse --show-toplevel)/.deps/install/lib/pkgconfig" meson setup <dir> misrc_tools`
  (run from the checkout, whose `.deps/install` the build or the worktree's symlink provides)
  and `ninja -C <dir> misrc_gui`.

Two e2e checks used to be timing-sensitive on a loaded wm; both had real causes, now fixed:
- the overwrite-prompt cancel: `/stats` read `rec_pending` live but its text and status from
  the published snapshot (fixed 44c9f10; if it flakes again, look for another live read);
- before `b407a5c`, the first `/settings`.
The e2e also needs `/device` drained before `/start` (5a92062): wm has real CX cards at
device 0, and a lost selection captured one while the test still passed.

## Version

The `bump-tag` job in `selfhosted-deploy.yml` mints `v<X.Y.Z>-gdh.N` on the first code push
to `main`:
- X.Y.Z is the highest plain upstream release tag reachable from HEAD; the job fetches
  harrypm's tags itself.
- N is one past the highest `-gdh.N` already minted on that base.

So a release sync produces `-gdh.1` with no hand tagging, provided no other code PR reaches
`main` first. Check it after merge:
- `git ls-remote --tags origin 'v<X.Y.Z>-gdh.*'`;
- `~/.local/bin/misrc_gui --version` on wm, cs0 and air0 (launch from the Mac's Terminal);
- the Start Menu install on win0.

Never push a plain upstream `v*` tag to the fork: its tag trigger would build and install
upstream's tree on every machine.

## History

| Sync | Conflicts |
| --- | --- |
| 2026-12-23, v1.3.1 + 24 (`edd1706`, 100 commits; merge `bac4ce7`) | 13 files, 36 blocks, none fork-only. `gui_ui.c` 10, `gui_dropdown.c` 5 and `misrc_gui.c` 5 (both sides), `gui_settings.c` 4 and `gui_app.h` 3 (fork), `meson.build` 2 (fork's hsdaoh probe behind upstream's `is_web`), `gui_record.c` (upstream's `gui_record_flac_final_values`, true count inside it), `gui_capture.c`, `flac_writer.h`, the suite, `gui_playback_audio_stub.c` (upstream's OMIT macro replaces the weak pair). Reece: upstream `main`, Gain / 6dB stays local on a net client, no CXADC client build on air0. Silent clashes: **CX gain existed twice** (the fork's stepper row and functions auto-merged beside upstream's; preflight did not show it), 19 settings keys, `hifi34_format` 0..5, stop reasons and the callout poll in `--net-serve`, bare `panel_config_lock` spins, the X11 launch probe under Wayland, `file_utils.c` in two guard compile lines, `gui_cvbs_*` stubs in `panel_source_harness.c`, `gui_app_stop_recording_for` in `gui_record_limit_harness.c`, the disk-guard note as stop status in the capture-meta selftest (a RAW run into tmpfs `/tmp` trips the guard) |
| 2026-12-12, v1.2.9 (28 commits; exactly the tag, 4 macOS CXADC commits past it deferred) | 13 files. Reece: take **upstream's net fanout** (spool, pacing, byte-count clean end), keep the fork's write-tap feeder, port `ended_capture_lost` into `client_stream_complete`; the fork fanout and `net_fanout_harness.c` retired, `check_net_fanout_runtime` removed, "net capture boundaries" rewritten. `gui_net.c` 28 blocks (fork server + upstream stream code; `server_free` now destroys the fork's mutexes, after the `srv->app` block), `flac_writer.c/.h` (upstream's output queue + the fork's `last_write_errno` fed from both paths), `threading.h` (fork clamp, then upstream's rtkit fallback), `gui_capture.c` (realign + monitor tap; no `gui_net_tap_*`), `gui_record.c` (both start lines), `gui_app.h` (fork), `gui_dropdown.c` (`PANE_OP_LAYOUT` 0-3), `gui_panel.c/.h` + `panel_registry.c` (Quad slots with the fork's per-pane source on the top pair: `panel_slot_render_channel`, `process_config_panels(config, row, ...)`). Silent clashes: `s_callback_count` removed upstream, the fanout's pointer API, `client_get`'s signature, `net_cond_wait_ms` shim, the Quad Full right-click (`panel_channel_hidden`), widened `panel_view_*[64]` / `video_decoder_*[192]` ported to `gui_settings.h`, the pane-menu guard signature. Upstream's new GLFW probe exposed a stale `.deps/install` `.pc` prefix (a deleted worktree) that had silently linked system raylib 5.5 |
| 2026-12-01, v1.2.8 + bc427ef (`edfa5f0`, 66 commits; merge `f5c03c8`) | 32 files. **Reece reversed the posture: upstream first.** Retired: the ordered record FIFO (upstream's spill now keeps order), the grow-only ring counters, the CXADC RF B toggle, client-records-on-server + `net_client_record_local`, the pre-adopted WAV API, the Local Save refusal. Kept: the net server + settings table, the fork features, and hunks for the local spill dir, the true FLAC count and no self-install. The fork's record features moved into the new `output/gui_record_gdh.c` (#included, `gui_record_gdh_*` hooks). Ingest metadata is back beside capture metadata (two buttons); Preview is last. `gui_record.c` 80 blocks, `gui_ui.c` 22, `gui_net.c` 18 (the fork server + upstream's client stream machinery; three seams lost a closing brace or a variable), `gui_cxadc.c` 9, `misrc_gui.c` 8. Silent clashes: the overlay `to_logical_w` division (again), `DEVICE_TYPE_RTLSDR` needs RTL-SDR to compile, the stub pair in `gui_playback_audio_stub.c` (now weak), the ingest rows positionally in the round-trip harness, the Clay-text guard (now function-scoped). Upstream's own failing test: `gui_rf_playback_start` |
| 2026-11-11, v1.2.7 (`b5a3cf5`, 155 commits; merge `55ba9c3`) | 24 files: `gui_ui.c` (26 hunks: fork effective-recording model extended to the M-Client, upstream's mode toggle + hold menu replace the fork's direct-pick buttons by Reece's call); `gui_record.c` (14, toward the FIFO; Local Save and `gui_record_clock` dropped, macOS stops onto the session); `gui_net.c` (13: fork fanout/registry/`/set`, `/monitor/` routing on the shared listener, fanout telemetry from the fork's fanout); `misrc_gui.c` (8); `gui_cxadc.c` (6: open_count + upstream's Windows WMI fallback in the fork's per-card helper); `gui_settings.c` (fork + M-Client profile hooks; `gen_tape_format`, `monitor_local_save_*` appended); `gui_simulated.c` (upstream testgen + fork counter); `meson.build`; `build-deps-unix.sh`; 14 small. Silent clashes: `gui_net_is_client` now true in mode 4; hsdaoh Opus tap via the removed `gui_net_tap_audio`; `ingest_*` in `gui_monitor_settings.c`; stack buffer to CLAY_TEXT; overlay `to_logical_w`; unbounded opus/openh264 builds; three short guard windows; usage `%s` count. Reece's calls: exactly the tag (c1dae40 deferred), no self-install, Local Save refused, CLI true total_samples, upstream mode toggle. The e2e exposed two latent net races (5a92062, 44c9f10) |
| 2026-10-21, v1.2.6 (`9c3894c`, 25 commits; merge `2deb08a`) | 14 files: `buffer_manager.c/.h` (observer + tap both); `meson.build` (hsdaoh probe combined, interleaved test blocks rebuilt); `gui_app.h` (fork); `gui_settings.c` (rebuilt: upstream helpers/pickers, fork load/save); `misrc_gui.c` (icons + modal frame, Space play/pause ahead of the net-aware disconnect, view_begin ahead of the shared layout); `gui_playback.c` (ABOVE); `gui_record.c` (session paths widened, `check_output_paths` + video/CC); `gui_extract.c` (unpack switch follows per-block B); `gui_cvbs.c`, `gui_vhs_fm.c`, `clay_renderer_raylib.c` (upstream); `gui_ui.c` (locks merged); `ci_guard_tests.py`. Silent clashes: `s_metadata_window_open`; defaults/sanitize/namer copies in the table; `gui_net.c` `val[600]`; two upstream tests written against upstream's settings/finalize; four stale guards. Reece adopted settings format 2, oversize-loads-empty, and upstream's `gui_font` measure |
| 2026-10-07, v1.2.4 + `c1b231b` (`74c24dc`) | `build.yml` (upstream's side); `meson.build`, `build-appimage-local.sh` (both; mediamtx kept); `gui_settings.c` (fork's side, `.s8`/`.s16` preview ported to the table); `misrc_gui.c` (usage/args both, fork's `--auto-record` renamed `--headless-record`, window on upstream's `MISRC_WINDOW_CLASS_TITLE`); `gui_cxadc.c` (RF B handshake + tap gate, `open_count`); `gui_record.c` (direct tap ported onto `gui_record_session_t`); `ci_guard_tests.py`. Silent clashes: upstream's direct-RAW callbacks on globals the fork removed; `import textwrap` dropped; a comment naming `InitWindow()` fooled a guard; libc direct-include guard vs two fork harnesses. Reece adopted upstream's RAW model, retiring 27c020f/612c086 |
| 2026-10-01, v1.2.3 (`f693070`) | `gui_settings.c` (took the fork's side again; upstream's `.u8`/`.u16` change to `refresh_auto_names` vanished with it and was ported into the table, `--video-name-test` gained a RAW pass); `gui_record.h` (both appended); `gui_record.c` `raw_writer_thread` (bytes-written accounting in the fork's `wctx->app` form, `acc_raw[]` too). Silent clash: the new `gui_record_get_live_output_bytes` used `s_recording_app` / `s_record_path_a/b`, gone in the fork, rewritten on `s_active`. Upstream's `.u8`/`.u16` names on signed samples: Reece chose unsigned offset-binary data (27c020f, upstream-bound) |
| 2026-09-25, v1.2.2 | `gui_settings.c` (upstream's defaults block against the fork's empty side -- took the fork's side); `gui_cxadc.c` (the fork's `open_count` + upstream's `saved_errno`). Silent clashes: upstream's `flac_threads` default (8 -> min(8, cores)) vanished with the fork's side of `gui_settings.c` again and was ported with a `get_num_cores` stub in the round-trip harness; the `PROMPT_*` logs moved into `dev/` |
| 2026-09-17, v1.2.1 + `e8bf5d7` (`5a24859`) | `gui_settings.c` (upstream's whole hand-written block against the fork's empty side -- took the fork's side); `misrc_gui.c` (`print_usage`). Silent clashes: upstream's FLAC default change (level 4->8, threads 0->8) vanished with the fork's side of `gui_settings.c` and was ported by hand; `cxadc_perm_help_pending` (a `gui_app` struct-layout change -- build `--clean`); the new startup `flac_threads == 0` popup, which no headless mode can reach |
| 2026-09-14, v1.2.0 + `c051361` (`7853b35`) | `gui_app.h` and `gui_settings.c` (settings port); `gui_capture.c` (autostop helpers next to the fork's effective state; `a7d1511` merged silently); `misrc_gui.c` (Space lock); `gui_net.c` (idle probe); `gui_ui.c` (mode lock). Silent clash: `cxadc_hw_rate_khz` |
| 2026-09-06, v1.1.9 (`60f5d1d`) | `gui_ui.c` (toolbar); the stats harness `"Preview"` stub |
| 2026-09-02, v1.1.8 (`7b92f44`); `38814fe`; `e9ddaf6` | by hand, before this skill existed |

## Next sync

Read the v1.3.1 and v1.2.8 rows above first. Look for a fork feature upstream has since
shipped under another name: both auto-merge. Known upstream defects to recheck (owed to harrypm only if
Reece asks): `DEVICE_TYPE_RTLSDR` is used unconditionally, so a build without RTL-SDR does not
compile; `/start` before `/device` in upstream's net poll; `/rf` fed only from the hsdaoh
callback (`gui_net_tap_rf/audio`); the stray `-Wcomment` at
`gui_capture.c` (37351f8). Before building, check that `.deps/install`'s `.pc` files name the
main checkout's prefix: a stale one now fails meson's GLFW probe instead of linking raylib 5.5.
