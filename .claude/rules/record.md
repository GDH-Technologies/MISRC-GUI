---
paths:
  - "misrc_tools/misrc_gui/output/**"
  - "misrc_tools/common/flac_writer.*"
  - "misrc_tools/common/wave.*"
  - "misrc_tools/misrc_gui/processing/gui_extract.*"
  - "misrc_tools/misrc_gui/input/gui_cxadc*"
  - "misrc_tools/misrc_gui/input/gui_playback*"
  - "misrc_tools/misrc_gui/net/gui_stop_callout.*"
  - "misrc_tools/misrc_capture.c"
  - "misrc_tools/test/gui_record*"
  - "misrc_tools/test/flac_writer*"
---

# Record path, FLAC and RAW output

What a recording writes, in which order, and the GDH hunks kept inside upstream's record
code.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

- One producer per record ring (v1.2.4, `dev/prompt_cxadc_direct_native_raw_stream_readme.md`):
  a direct-RAW channel's `BUF_RECORD_A/B` is fed only by the CXADC capture-thread tap, and
  extraction skips it (the direct mask in `gui_extract_set_recording`). The tap gate latches
  the record decision once per RF iteration for both channels (c1b231b), and
  `gui_record_stop` disables the taps and waits them idle before `is_recording` clears.
  Guarded ("raw direct passthrough contract").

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

- `common/flac_writer.c`'s `initial_tags` hunk (tags appended to the VORBIS_COMMENT block at
  encoder init, so a crash keeps the asset link) is fork-only: keep it on every upstream sync,
  together with the finalize rule above. The block order and the 4096 padding must not change.

- Stop callout (upstream v1.3.1, `docs/STOP_CALLOUT.md`): every recording stop is announced with a
  reason on `127.0.0.1:28092` (`MISRC_STOP_CALLOUT_PORT`; 0 = off, use it in tests), and "Follow
  external stop" (`stop_callout_follow`, off) obeys other apps. A new stop site passes its reason:
  `gui_app_stop_recording_for`, or `gui_record_set_next_stop_reason` before a capture stop. In a
  failure stop keep `gui_net_note_failed_stop()` directly above `gui_app_stop_capture` (guarded).
  `--net-serve` polls `misrc_poll_stop_callout` as the windowed loop does.

- v1.2.6 behaviour now on the fork: Space in Playback mode pauses/resumes (live capture keeps
  start/stop, refused while recording); record start refuses a missing output directory,
  duplicate or invalid output names, and a name that would not fit (the auto-namers refuse
  rather than truncate); the overwrite prompt lists every enabled output including audio,
  reference video and captions (`gui_record_check_output_paths`).
