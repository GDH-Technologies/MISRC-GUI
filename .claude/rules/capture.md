---
paths:
  - "misrc_tools/misrc_gui/input/**"
  - "misrc_tools/misrc_gui/processing/**"
  - "misrc_tools/common/frame_parser.*"
  - "misrc_tools/common/buffer_manager.*"
  - "misrc_tools/common/extract.*"
  - "misrc_tools/common/ringbuffer*"
  - "misrc_tools/common/cxadc_rate_tiers.h"
  - "misrc_tools/common/device_enum.*"
---

# CXADC capture

Card rates, gain and the Windows and macOS backends.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

- Windows cxadc is not at parity (`dev/cxadc_win_lockstep_notes.md`, upstream v1.2.1+):
  `gui_cxadc_get_sample_rate_hz` returns false on Windows, so that path always assumes the
  40/20 clockgen baseline and never detects a stock 28.6 card. Since v1.2.7 (`4245e58`,
  direct WMI) Windows has its OWN 10-bit -> 8-bit fallback for a denied config write
  (PutInstance, non-admin): `cxadc_apply_tenbit_mode_card` takes the EACCES/EPERM branch on
  both platforms with platform-specific stderr/status text. Keep the two texts separate; the
  sysfs `chgrp` fix named on Linux does not exist on Windows. A native macOS CXADC backend
  (`input/gui_cxadc_macos.c`) is stock 8-bit only: the tenbit toggle refuses there.

- CXADC rates are measured (v1.2.4): GUI device enumeration briefly reads each card once per
  session (`MISRC_GUI_NO_CXADC_RATE_PROBE=1` opts out; a card another process holds is EBUSY
  and skipped), and capture start probes, then aligns, the cards it opened (`[CXADC]
  sync-start:` in the log) before the RF thread runs.

- CXADC gain (v1.3.1 sync): upstream's sidebar Gain / 6dB rows (`gui_ui_cxadc_gain_click`)
  replaced the fork's stepper. Fork hunks kept there: the red tint above level 10, a capture-log
  line for a change during a recording, and the read-back check in `gui_cxadc_set_level`. The
  saved picks (`cxadc_level_a/b`, `cxadc_sixdb_a/b`, -1 = leave the driver's value) are
  client-local: the rows act on THIS machine's cards, on a net client too (Reece, 2026-12-23).
