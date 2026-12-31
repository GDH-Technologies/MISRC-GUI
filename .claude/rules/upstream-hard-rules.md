---
paths:
  - "misrc_tools/**"
  - "third_party/**"
  - "scripts/**"
  - "docs/**"
  - "README.md"
---

# Upstream's hard rules, mirrored

Rules upstream wrote into its `dev/` notes, mirrored here at each sync. A new one from a sync
is added here, or to the area rule it belongs to.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

- Every C file includes the header of each libc function it calls itself, never through a
  platform-conditional transitive include: MSYS2 makes an implicit declaration a hard error,
  and `meson.build` now passes `-Werror=implicit-function-declaration` (and friends) on every
  platform. Guarded ("libc direct-include contract"), fork harnesses included.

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
