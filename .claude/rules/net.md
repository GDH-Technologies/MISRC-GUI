---
paths:
  - "misrc_tools/misrc_gui/net/**"
  - "misrc_tools/test/net_*"
  - "misrc_tools/test/gui_net_*"
  - "misrc_tools/test/gui_monitor_*"
  - "misrc_tools/test/monitor_*"
---

# Net mode, Monitor and Remote

The fork's legacy server, upstream's fanout and client, and the MISRC-M/2 M-Client.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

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
