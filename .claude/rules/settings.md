---
paths:
  - "misrc_tools/misrc_gui/core/gui_settings*"
  - "misrc_tools/misrc_gui/core/gui_app.h"
  - "misrc_tools/misrc_gui/core/gui_session.*"
  - "misrc_tools/misrc_gui/core/gui_capture_meta.*"
  - "misrc_tools/misrc_gui/output/gui_capture_sidecar.*"
  - "misrc_tools/misrc_gui/ui/gui_capture_meta_panel.*"
  - "misrc_tools/test/gui_settings_*"
  - "misrc_tools/test/gui_capture_meta_*"
---

# Settings and capture metadata

The settings descriptor table, the settings file format, and capture metadata, which is not a
setting.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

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

- Headless modes that call `gui_settings_load`/`save` without `--config` hit the LIVE settings
  file of whoever runs them: `--headless-record` saves defaults before the override applies, and
  `--video-settings-test` rewrote it with probe values until it got a scratch path. On wm that
  file is the running server's; never run those bare on a host with a live GUI.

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
