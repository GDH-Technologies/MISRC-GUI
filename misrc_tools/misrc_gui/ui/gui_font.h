#ifndef GUI_FONT_H
#define GUI_FONT_H

#include <stdbool.h>
#include <stddef.h>
#include "raylib.h"

/* UI-thread only. Keep the embedded fonts for their existing glyphs and lazily
 * cache missing glyphs from installed fonts. Measurement and drawing must use
 * the same fallback, including Clay slices which are not NUL terminated. */
Vector2 gui_font_measure_text(Font font, const char *text, float size, float spacing);
Vector2 gui_font_measure_text_n(Font font, const char *text, size_t length, float size, float spacing);
void gui_font_draw_text(Font font, const char *text, Vector2 position, float size, float spacing, Color tint);
void gui_font_unload(void);

/* Draw a font loaded from TTF data at the size its text is drawn at, on whole
 * device pixels, instead of scaling its base-size atlas. `ttf` must outlive
 * the font (embedded data); `codepoints` (NULL = 32..) is copied. Measurement
 * is unchanged. Fonts not registered, and transforms that are not a uniform
 * scale plus translation, keep the scaled path. */
void gui_font_register_scalable(Font font, const unsigned char *ttf, int ttf_size,
                                const int *codepoints, int codepoint_count);

/* Exposed for tests. The device scale and offset of rlgl's transform followed
 * by its modelview, if both are a uniform positive scale plus translation. */
bool gui_font_device_transform(Matrix transform, Matrix modelview, float *scale, Vector2 *offset);
/* The device pixel each glyph's pen snaps to when `text` is drawn at
 * `position` under `scale`/`offset`. Returns the glyph count (newlines
 * excluded); at most `max` positions are written. */
size_t gui_font_snap_positions(Font font, const char *text, Vector2 position, float size, float spacing,
                               float scale, Vector2 offset, Vector2 *out, size_t max);

#endif
