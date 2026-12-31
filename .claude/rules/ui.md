---
paths:
  - "misrc_tools/misrc_gui/ui/**"
  - "misrc_tools/misrc_gui/visualization/**"
  - "misrc_tools/misrc_gui/core/misrc_gui.c"
  - "scripts/patches/**"
---

# UI: scale, Wayland, text, launch

UI scale and native Wayland, text measure and draw, and how the GUI starts on Linux.

Moved word for word from `.claude/CLAUDE.md` on 2026-12-31. That file's "Rules by area"
section is the index of these rules.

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

- UI text measure and draw go through upstream's `ui/gui_font.c` since v1.2.6
  (`gui_font_measure_text_n` in `Raylib_MeasureText`, `gui_font_draw_text`): it decodes UTF-8,
  which retired the fork's own measure fix, and loads glyphs the embedded fonts lack
  (codepoints 32-287) on demand from system fonts (`fc-match` on Linux). That an em dash
  (U+2014) now draws on wm is not verified; until it is, keep UI strings to Latin-1 and the
  middle dot (U+00B7).

- Linux launch (v1.3.1 sync): upstream exits 1 without an X server; the fork asks
  `gui_ui_launch_needs_x11()` first, so native Wayland needs none. After that the GUI runs in a
  forked child of the GPU-rescue supervisor: a window's `_NET_WM_PID` is the child's pid.
