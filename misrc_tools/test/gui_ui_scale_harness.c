#include "gui_ui_scale.h"

#include <math.h>
#include <stdio.h>

static int failures = 0;

static void expect_true(int condition, const char *message)
{
    if (condition) return;
    fprintf(stderr, "FAIL: %s\n", message);
    failures++;
}

static void expect_float(float actual, float expected, const char *message)
{
    if (fabsf(actual - expected) < 0.0001f) return;
    fprintf(stderr, "FAIL: %s (actual %.4f, expected %.4f)\n",
            message, (double)actual, (double)expected);
    failures++;
}

int main(void)
{
    gui_ui_zoom_state_t state = {0};

    expect_true(gui_ui_scale_sanitize_percent(75) == 75,
                "minimum persisted scale remains valid");
    expect_true(gui_ui_scale_sanitize_percent(300) == 300,
                "maximum persisted scale remains valid");
    expect_true(gui_ui_scale_sanitize_percent(200) == 200,
                "the former 200 ceiling remains a valid persisted step");
    expect_true(gui_ui_scale_sanitize_percent(0) == 100,
                "invalid low persisted scale falls back to 100");
    expect_true(gui_ui_scale_sanitize_percent(999) == 100,
                "invalid high persisted scale falls back to 100");
    expect_true(gui_ui_scale_sanitize_percent(137) == 100,
                "persisted scale outside the supported steps falls back to 100");
    expect_true(gui_ui_scale_parse_percent("150") == 150,
                "valid persisted scale parses");
    expect_true(gui_ui_scale_parse_percent(NULL) == 100,
                "missing persisted scale falls back to 100");
    expect_true(gui_ui_scale_parse_percent("") == 100,
                "empty persisted scale falls back to 100");
    expect_true(gui_ui_scale_parse_percent("250") == 250,
                "a step above the former 200 ceiling now parses");
    expect_true(gui_ui_scale_parse_percent("310") == 100,
                "out-of-range persisted scale falls back to 100");
    expect_true(gui_ui_scale_parse_percent("125junk") == 100,
                "persisted scale with trailing data is rejected");
    expect_true(gui_ui_scale_parse_percent("999999999999999999999") == 100,
                "overflowed persisted scale falls back to 100");

    expect_true(gui_ui_scale_step_percent(100, 1) == 110,
                "keyboard zoom-in advances one scale step");
    expect_true(gui_ui_scale_step_percent(100, -1) == 90,
                "keyboard zoom-out retreats one scale step");
    expect_true(gui_ui_scale_step_percent(75, 1) == 80,
                "keyboard zoom-in preserves the 75-to-80 transition");
    expect_true(gui_ui_scale_step_percent(80, -1) == 75,
                "keyboard zoom-out preserves the 80-to-75 transition");
    expect_true(gui_ui_scale_step_percent(300, 1) == 300,
                "keyboard zoom-in stops at the upper bound");
    expect_true(gui_ui_scale_step_percent(200, 1) == 210,
                "keyboard zoom-in continues past the former 200 ceiling");
    expect_true(gui_ui_scale_step_percent(75, -1) == 75,
                "keyboard zoom-out stops at the lower bound");
    expect_true(gui_ui_scale_step_percent(150, 0) == 150,
                "zero keyboard direction leaves scale unchanged");

    expect_float(gui_ui_stats_width_scale(75), 1.0f,
                 "stats preserve the existing zoom-out behavior");
    expect_float(gui_ui_stats_width_scale(100), 1.0f,
                 "stats preserve the default layout exactly");
    expect_float(gui_ui_stats_width_scale(0), 1.0f,
                 "invalid stats scale uses the default");
    // The effective scale (desktop x zoom) is off the 10% grid whenever the
    // desktop is: a 137% scale is real, not invalid.
    expect_float(gui_ui_stats_width_scale(137) * 1.37f, 1.222f,
                 "an off-grid effective scale damps like any other");
    expect_float(gui_ui_stats_width_scale(110) * 1.1f, 1.06f,
                 "110 percent UI zoom gives 106 percent stats width");
    expect_float(gui_ui_stats_width_scale(150) * 1.5f, 1.3f,
                 "150 percent UI zoom gives 130 percent stats width");
    expect_float(gui_ui_stats_width_scale(200) * 2.0f, 1.6f,
                 "200 percent UI zoom gives 160 percent stats width");
    expect_float(gui_ui_stats_width_scale(400) * 4.0f, 2.8f,
                 "a 200 percent zoom on a 2x desktop gives 280 percent stats width");
    expect_float(gui_ui_stats_width_scale(999) * 4.0f, 2.8f,
                 "an effective scale past the ceiling clamps to it");
    float previous_stats_scale = 1.0f;
    for (int percent = 110; percent <= 200; percent += 10) {
        float scale = (float)percent / 100.0f;
        float stats_scale = scale * gui_ui_stats_width_scale(percent);
        expect_true(stats_scale > previous_stats_scale && stats_scale < scale,
                    "stats width grows monotonically but slower than the main UI");
        previous_stats_scale = stats_scale;
    }

    gui_ui_channel_spacing_t spacing = gui_ui_get_channel_spacing(false, 1.0f);
    expect_float(spacing.vu_column_width, 70.0f,
                 "full status labels keep the original VU column");
    expect_true(spacing.horizontal_gap == 4,
                "full status labels keep the original horizontal gap");
    spacing = gui_ui_get_channel_spacing(true, 1.0f);
    expect_float(spacing.vu_column_width, 51.0f,
                 "compact default VU keeps a 35px bar and two 8px margins");
    spacing = gui_ui_get_channel_spacing(true, 2.0f);
    expect_float(spacing.vu_column_width, 43.0f,
                 "200 percent compact VU keeps a 35 logical pixel bar");
    expect_true(spacing.horizontal_gap == 2,
                "200 percent compact horizontal gap caps at four physical pixels");
    // The caller supplies the current label choice, not a guessed width or
    // the next-frame hysteresis state. Enter and leave without a separate latch.
    const bool compact_labels[] = { false, true, true, false, false, true };
    for (unsigned int i = 0; i < sizeof(compact_labels) / sizeof(compact_labels[0]); i++) {
        spacing = gui_ui_get_channel_spacing(compact_labels[i], 1.7f);
        expect_float(spacing.vu_column_width,
                     compact_labels[i] ? 35.0f + 16.0f / 1.7f : 70.0f,
                     "170 percent spacing follows each frame's actual status labels");
        expect_true(spacing.horizontal_gap == (compact_labels[i] ? 2 : 4),
                    "horizontal gaps follow the same frame's actual status labels");
    }
    spacing = gui_ui_get_channel_spacing(true, 0.75f);
    expect_float(spacing.vu_column_width, 35.0f + 16.0f / 0.75f,
                 "compact labels also cap margins when zoomed out");
    expect_true(spacing.horizontal_gap == 4,
                "zoom-out never enlarges the original horizontal gap");
    const float invalid_render_scales[] = { 0.0f, -1.0f, NAN, INFINITY };
    for (unsigned int i = 0; i < sizeof(invalid_render_scales) / sizeof(invalid_render_scales[0]); i++) {
        spacing = gui_ui_get_channel_spacing(true, invalid_render_scales[i]);
        expect_float(spacing.vu_column_width, 70.0f,
                     "invalid render scale keeps a safe VU column");
        expect_true(spacing.horizontal_gap == 4,
                    "invalid render scale keeps a safe horizontal gap");
    }
    const int spacing_percents[] = { 75, 80, 90, 100, 110, 120, 130, 140, 150, 160, 170, 180, 190, 200 };
    const float backing_scales[] = { 1.0f, 1.5f, 2.0f };
    for (unsigned int zoom = 0; zoom < sizeof(spacing_percents) / sizeof(spacing_percents[0]); zoom++) {
        for (unsigned int backing = 0; backing < sizeof(backing_scales) / sizeof(backing_scales[0]); backing++) {
            float render_scale = (float)spacing_percents[zoom] / 100.0f * backing_scales[backing];
            for (int compact = 0; compact <= 1; compact++) {
                spacing = gui_ui_get_channel_spacing(compact, render_scale);
                expect_true(spacing.vu_column_width >= GUI_UI_VU_BAR_WIDTH &&
                            spacing.vu_column_width <= 70.0f,
                            "spacing never shrinks the VU bar or enlarges its column");
                if (compact) {
                    float margin_px = (spacing.vu_column_width - GUI_UI_VU_BAR_WIDTH) *
                                      0.5f * render_scale;
                    float gap_px = (float)spacing.horizontal_gap * render_scale;
                    expect_true(margin_px <= 8.0001f && gap_px <= 4.0001f,
                                "compact empty margins respect their physical pixel caps");
                } else {
                    expect_float(spacing.vu_column_width, 70.0f,
                                 "full labels keep original spacing at every zoom/backing scale");
                    expect_true(spacing.horizontal_gap == 4,
                                "full labels keep the original gap at every zoom/backing scale");
                }
            }
        }
    }

    expect_float((float)GUI_UI_SCALE_HUD_DURATION_S,
                 1.5f,
                 "zoom HUD uses the requested 1.5-second lifetime");
    expect_float((float)GUI_UI_SCALE_HUD_FADE_S,
                 0.3f,
                 "zoom HUD reserves the final 0.3 seconds for fading");
    expect_true(GUI_UI_SCALE_HUD_DURATION_S > GUI_UI_SCALE_HUD_FADE_S,
                "zoom HUD lifetime is longer than its fade interval");
    expect_float(gui_ui_scale_hud_opacity(GUI_UI_SCALE_HUD_DURATION_S),
                 1.0f,
                 "zoom HUD begins fully opaque");
    expect_float(gui_ui_scale_hud_opacity(GUI_UI_SCALE_HUD_FADE_S),
                 1.0f,
                 "zoom HUD remains opaque until the fade interval");
    expect_float(gui_ui_scale_hud_opacity(GUI_UI_SCALE_HUD_FADE_S / 2.0),
                 0.5f,
                 "zoom HUD fades linearly near its deadline");
    expect_float(gui_ui_scale_hud_opacity(0.0),
                 0.0f,
                 "zoom HUD is hidden at its deadline");
    expect_float(gui_ui_scale_hud_opacity(-0.1),
                 0.0f,
                 "zoom HUD remains hidden after its deadline");

    expect_true(gui_ui_modal_max_extent(320, 1080) == 296,
                "wide modal is clamped inside a 320px logical viewport");
    expect_true(gui_ui_modal_max_extent(180, 780) == 156,
                "tall modal is clamped inside a 180px logical viewport");
    expect_true(gui_ui_modal_max_extent(1920, 1080) == 1080,
                "modal keeps its configured cap on a wide viewport");
    expect_true(gui_ui_modal_max_extent(10, 420) == 1,
                "modal extent remains valid on a degenerate viewport");

    expect_true(gui_ui_toolbar_uses_two_rows(1239, 1300),
                "2478px screenshot at 200 percent uses two toolbar rows");
    expect_true(gui_ui_toolbar_uses_two_rows(320, 500),
                "extremely narrow logical layouts keep the compact toolbar policy");
    expect_true(gui_ui_toolbar_uses_two_rows(1425, 1450),
                "long labels wrap when the default window cannot fit them");
    expect_true(!gui_ui_toolbar_uses_two_rows(1425, 1400),
                "default window stays one row when its current labels fit");
    expect_true(!gui_ui_toolbar_uses_two_rows(1920, 1500),
                "wide logical layouts keep the original single row");

    expect_true(gui_ui_get_status_layout_mode(1090, 700, false) ==
                    GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "large-scale screenshot width uses compact single-row status");
    expect_true(gui_ui_get_status_layout_mode(
                    GUI_UI_STATUS_COMPACT_BREAKPOINT - 1, 900, false) ==
                    GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "width below full status breakpoint uses compact labels");
    expect_true(gui_ui_get_status_layout_mode(
                    GUI_UI_STATUS_COMPACT_BREAKPOINT, 900, false) ==
                    GUI_UI_STATUS_LAYOUT_FULL_SINGLE,
                "full status breakpoint restores the original labels");
    expect_true(gui_ui_get_status_layout_mode(1425, 900, false) ==
                    GUI_UI_STATUS_LAYOUT_FULL_SINGLE,
                "default window keeps full status labels at stock size");
    expect_true(gui_ui_get_status_layout_mode(1425, 900, true) ==
                    GUI_UI_STATUS_LAYOUT_FULL_SINGLE,
                "recording keeps full status labels at stock size");
    expect_true(gui_ui_get_status_layout_mode(
                    GUI_UI_STATUS_RECORDING_MINIMAL_BREAKPOINT - 1,
                    900, true) == GUI_UI_STATUS_LAYOUT_MINIMAL_SINGLE,
                "narrow recording layout hides runway and lower-priority groups");
    expect_true(gui_ui_get_status_layout_mode(
                    GUI_UI_STATUS_RECORDING_MINIMAL_BREAKPOINT,
                    900, true) == GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "recording minimal breakpoint restores the compact row");
    expect_true(gui_ui_get_status_layout_mode(
                    GUI_UI_STATUS_RECORDING_FULL_BREAKPOINT, 900, true) ==
                    GUI_UI_STATUS_LAYOUT_FULL_SINGLE,
                "wide recording layout restores full status labels");
    expect_true(gui_ui_get_status_layout_mode(1000, 700, false) ==
                    GUI_UI_STATUS_LAYOUT_MINIMAL_SINGLE,
                "quarter-scale boundary preserves plot height with one minimal row");
    expect_true(gui_ui_get_status_layout_mode(1001, 700, false) ==
                    GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "one pixel beyond quarter width stays a compact single row");
    expect_true(gui_ui_get_status_layout_mode(1000, 701, false) ==
                    GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "one pixel beyond quarter height stays a compact single row");
    expect_true(gui_ui_get_status_layout_mode(759, 900, false) ==
                    GUI_UI_STATUS_LAYOUT_MINIMAL_SINGLE,
                "extremely narrow status bar remains a minimal single row");
    expect_true(gui_ui_get_status_layout_mode(760, 900, false) ==
                    GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE,
                "tiny breakpoint itself remains a compact single row");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_FULL_SINGLE, true, 1600, 1599),
                "wide error and reserved readouts fit one row with space to spare");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_FULL_SINGLE, true, 1600, 1600),
                "wide error remains one row at the exact width boundary");
    expect_true(gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_FULL_SINGLE, true, 1600, 1601),
                "wide error gets a dedicated row when one pixel short");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE, true, 1000, 999),
                "compact error uses one row when the complete content fits");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE, true, 1000, 1000),
                "compact error remains one row at the exact width boundary");
    expect_true(gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE, true, 1000, 1001),
                "compact error gets a dedicated row when one pixel short");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_MINIMAL_SINGLE, true, 320, 1600),
                "minimal profile remains one row even when showing an error");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_COMPACT_SINGLE, false, 1000, 1600),
                "normal compact status remains one row");
    expect_true(!gui_ui_status_uses_two_rows(GUI_UI_STATUS_LAYOUT_FULL_SINGLE, false, 1600, 1800),
                "normal wide status does not gain an error row");
    expect_true(!gui_ui_status_shows_extended_counters(
                    GUI_UI_STATUS_NARROW_BREAKPOINT - 1, false),
                "narrow status hides lower-priority counters");
    expect_true(gui_ui_status_shows_extended_counters(
                    GUI_UI_STATUS_NARROW_BREAKPOINT, false),
                "extended counters return at the narrow breakpoint");
    expect_true(!gui_ui_status_shows_extended_counters(
                    GUI_UI_STATUS_RECORDING_NARROW_BREAKPOINT - 1, true),
                "recording keeps extended counters hidden until they fit");
    expect_true(gui_ui_status_shows_extended_counters(
                    GUI_UI_STATUS_RECORDING_NARROW_BREAKPOINT, true),
                "recording restores extended counters at its wider breakpoint");

    expect_true(gui_ui_status_uses_fault_summary(true, false, false, true),
                "a hidden nonzero missed counter retains a summary");
    expect_true(gui_ui_status_uses_fault_summary(false, true, true, false),
                "a hidden nonzero error counter retains a summary");
    expect_true(gui_ui_status_uses_fault_summary(true, true, false, false),
                "both hidden nonzero counters retain a summary");
    expect_true(!gui_ui_status_uses_fault_summary(false, false, false, false),
                "hidden zero counters need no fault summary");
    expect_true(!gui_ui_status_uses_fault_summary(true, true, true, true),
                "visible nonzero counters do not get a duplicate summary");
    expect_true(!gui_ui_status_uses_fault_summary(true, false, true, false),
                "hiding a zero error count does not duplicate visible missed faults");
    expect_true(!gui_ui_status_uses_fault_summary(false, true, false, true),
                "hiding a zero missed count does not duplicate visible errors");
    expect_true(gui_ui_status_uses_fault_summary(true, true, true, false),
                "a hidden error summary survives beside the visible missed counter");
    expect_true(gui_ui_status_uses_fault_summary(true, true, false, true),
                "a hidden missed summary survives beside the visible error counter");

    gui_ui_zoom_result_t result =
        gui_ui_zoom_process(&state, 100, false, 0.25f, -0.5f);
    expect_true(!result.consumed && !result.changed && result.percent == 100,
                "plain wheel does not change UI scale");
    expect_float(result.passthrough_x, 0.25f,
                 "plain horizontal wheel passes through");
    expect_float(result.passthrough_y, -0.5f,
                 "plain vertical wheel passes through");

    result = gui_ui_zoom_process(&state, 100, true, 0.0f, 0.4f);
    expect_true(result.consumed && !result.step_attempted &&
                    !result.changed && result.percent == 100,
                "partial modified wheel is consumed but waits for a full step");
    result = gui_ui_zoom_process(&state, result.percent, true, 0.0f, 0.6f);
    expect_true(result.consumed && result.step_attempted &&
                    result.changed && result.percent == 110,
                "trackpad wheel remainder produces one zoom step");
    expect_float(result.passthrough_y, 0.0f,
                 "modified vertical wheel is not passed through");

    result = gui_ui_zoom_process(&state, result.percent, true, 0.0f, -1.0f);
    expect_true(result.changed && result.percent == 100,
                "negative modified wheel zooms out");

    result = gui_ui_zoom_process(&state, 100, true, 0.0f, 3.0f);
    expect_true(result.changed && result.percent == 130,
                "large modified wheel delta can cross multiple steps");

    // The wheel steps the desktop-relative zoom, 50-200%.
    result = gui_ui_zoom_process(&state, 200, true, 0.0f, 1.0f);
    expect_true(result.consumed && result.step_attempted &&
                    !result.changed && result.percent == 200,
                "upper-bound wheel attempt remains visible to HUD routing");
    result = gui_ui_zoom_process(&state, 50, true, 0.0f, -1.0f);
    expect_true(result.consumed && result.step_attempted &&
                    !result.changed && result.percent == 50,
                "lower-bound wheel attempt remains visible to HUD routing");
    result = gui_ui_zoom_process(&state, 50, true, 0.0f, 1.0f);
    expect_true(result.changed && result.percent == 60,
                "zooming in from the 50 percent floor steps by 10");

    result = gui_ui_zoom_process(&state, 100, true, 0.75f, 0.0f);
    expect_true(!result.consumed && !result.changed,
                "horizontal-only modified wheel keeps existing behavior");
    expect_float(result.passthrough_x, 0.75f,
                 "horizontal-only modified wheel passes through");

    state.wheel_remainder = 0.0f;
    (void)gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    (void)gui_ui_zoom_process(&state, 100, true, 0.75f, 0.0f);
    result = gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    expect_true(!result.step_attempted && !result.changed && result.percent == 100,
                "horizontal modified wheel clears stale vertical remainder");

    (void)gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    result = gui_ui_zoom_process(&state, 100, true, 1.0f, 0.05f);
    expect_true(!result.consumed && !result.changed && result.percent == 100,
                "horizontal-dominant diagonal gesture passes through");
    expect_float(result.passthrough_x, 1.0f,
                 "horizontal-dominant gesture preserves horizontal input");
    expect_float(result.passthrough_y, 0.05f,
                 "horizontal-dominant gesture preserves vertical noise");
    result = gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    expect_true(!result.changed && result.percent == 100,
                "horizontal-dominant gesture clears prior zoom remainder");

    state.wheel_remainder = 0.0f;
    (void)gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    (void)gui_ui_zoom_process(&state, 100, false, 0.0f, 0.0f);
    result = gui_ui_zoom_process(&state, 100, true, 0.0f, 0.5f);
    expect_true(!result.changed && result.percent == 100,
                "releasing the modifier clears a partial wheel gesture");

    // --- display scale detection -------------------------------------------

    expect_true(gui_ui_scale_snap_percent(1.0f) == 100,
                "a unity factor snaps to 100 percent");
    expect_true(gui_ui_scale_snap_percent(2.0f) == 200,
                "a 2x factor snaps to 200 percent");
    expect_true(gui_ui_scale_snap_percent(2.26f) == 230,
                "an off-grid factor snaps to the nearest 10 percent step");
    expect_true(gui_ui_scale_snap_percent(9.0f) == GUI_UI_SCALE_MAX_PERCENT,
                "an absurd factor clamps to the ceiling");
    expect_true(gui_ui_scale_snap_percent(0.5f) == GUI_UI_SCALE_MIN_PERCENT,
                "a tiny factor clamps to the floor");
    expect_true(gui_ui_scale_snap_percent(0.77f) == 75,
                "the off-grid 75 percent step wins below the 77.5 midpoint");
    expect_true(gui_ui_scale_snap_percent(0.79f) == 80,
                "80 percent wins above the 77.5 midpoint");
    expect_true(gui_ui_scale_snap_percent(0.0f) == 100,
                "a zero factor falls back to 100");
    expect_true(gui_ui_scale_snap_percent(-1.0f) == 100,
                "a negative factor falls back to 100");
    expect_true(gui_ui_scale_snap_percent(NAN) == 100,
                "a NaN factor falls back to 100");

    // A desktop that states its own scale is believed before physical density,
    // so the app matches the rest of the session rather than out-scaling it.
    expect_true(gui_ui_scale_from_display(2.0f, 5120, 600, 1.0f) == 200,
                "a reported 2x content scale wins over physical density");
    // Same 5120px/600mm panel (~217 PPI) with no content scale reported: the
    // physical fallback carries it instead.
    expect_true(gui_ui_scale_from_display(1.0f, 5120, 600, 1.0f) == 230,
                "physical density drives detection when no content scale exists");
    expect_true(gui_ui_scale_from_display(1.0f, 3840, 530, 1.0f) == 190,
                "a 184 PPI panel detects its own density");
    // Some HDMI panels report 0mm x 0mm. This must not divide by zero.
    expect_true(gui_ui_scale_from_display(1.0f, 3072, 0, 1.0f) == 100,
                "a monitor reporting no physical size falls back to 100");
    expect_true(gui_ui_scale_from_display(1.0f, 0, 0, 1.0f) == 100,
                "a monitor reporting nothing at all falls back to 100");
    // A framebuffer raylib already magnified must not be compensated twice.
    expect_true(gui_ui_scale_from_display(2.0f, 5120, 600, 2.0f) == 100,
                "an already-scaled backing framebuffer is not double-applied");
    // Detection only ever scales up; a sparse panel keeps 100 percent.
    expect_true(gui_ui_scale_from_display(1.0f, 1920, 1210, 1.0f) == 100,
                "a low-density panel is never scaled below 100 percent");
    expect_true(gui_ui_scale_from_display(NAN, 5120, 600, NAN) == 230,
                "non-finite platform readings are ignored, not propagated");

    // A fractional compositor scale is matched exactly, not snapped to the
    // 10% grid: 1.25 on a 1.25x GNOME output is 125%, the size of every other
    // window (2026-12-06). Only the DPI estimate stays on the grid.
    expect_true(gui_ui_scale_from_display(1.25f, 2560, 597, 1.0f) == 125,
                "a 1.25 content scale is 125%, not the grid's 130%");
    expect_true(gui_ui_scale_from_display(1.3333334f, 2560, 597, 1.0f) == 133,
                "a 4/3 content scale rounds to 133%");
    expect_true(gui_ui_scale_from_display(1.25f, 2560, 597, 1.25f) == 100,
                "a compositor-magnified 1.25 framebuffer is not scaled again");
    expect_true(gui_ui_scale_from_display(4.0f, 0, 0, 1.0f) == GUI_UI_SCALE_MAX_PERCENT,
                "an exact content scale is still capped at the maximum");

    expect_true(gui_ui_scale_should_follow(100, 200, true),
                "auto-follow adopts a newly detected scale");
    expect_true(gui_ui_scale_should_follow(100, 125, true),
                "auto-follow adopts an off-grid (exact) desktop scale");
    expect_true(!gui_ui_scale_should_follow(125, 125, true),
                "auto-follow is idle on an exact scale that already applies");
    expect_true(!gui_ui_scale_should_follow(200, 200, true),
                "auto-follow is idle when the detected scale already applies");
    expect_true(!gui_ui_scale_should_follow(100, 200, false),
                "a manually pinned scale is never overridden by auto-follow");

    // --- desktop-relative zoom ----------------------------------------------

    expect_true(gui_ui_zoom_sanitize_percent(50) == 50 &&
                    gui_ui_zoom_sanitize_percent(200) == 200 &&
                    gui_ui_zoom_sanitize_percent(130) == 130,
                "zoom accepts 50-200 percent on the 10 percent grid");
    expect_true(gui_ui_zoom_sanitize_percent(0) == 100,
                "a zoom of 0 (no key saved yet) means 100 percent");
    expect_true(gui_ui_zoom_sanitize_percent(40) == 100 &&
                    gui_ui_zoom_sanitize_percent(210) == 100 &&
                    gui_ui_zoom_sanitize_percent(75) == 100 &&
                    gui_ui_zoom_sanitize_percent(-100) == 100,
                "out-of-range or off-grid zoom falls back to 100 percent");
    expect_true(gui_ui_zoom_parse_percent("150") == 150 &&
                    gui_ui_zoom_parse_percent("50") == 50,
                "a persisted zoom parses");
    expect_true(gui_ui_zoom_parse_percent(NULL) == 100 &&
                    gui_ui_zoom_parse_percent("") == 100 &&
                    gui_ui_zoom_parse_percent("300") == 100 &&
                    gui_ui_zoom_parse_percent("120junk") == 100 &&
                    gui_ui_zoom_parse_percent("999999999999999999999") == 100,
                "a malformed or out-of-range persisted zoom is 100 percent");
    expect_true(gui_ui_zoom_step_percent(100, 1) == 110 &&
                    gui_ui_zoom_step_percent(100, -1) == 90,
                "zoom steps by 10 percent");
    expect_true(gui_ui_zoom_step_percent(200, 1) == 200 &&
                    gui_ui_zoom_step_percent(50, -1) == 50,
                "zoom stops at its bounds");
    expect_true(gui_ui_zoom_step_percent(60, -1) == 50 &&
                    gui_ui_zoom_step_percent(130, 0) == 130,
                "zoom steps down to the floor; a zero direction is a no-op");

    // wm: a 2x GNOME desktop under XWayland. 100% zoom must draw at the size
    // of every other app, i.e. 200% of the framebuffer -- not 100%, which
    // was half size, nor 150%, which was three quarters.
    expect_true(gui_ui_scale_effective_percent(200, 100) == 200,
                "100 percent zoom on a 2x desktop draws at the desktop's size");
    expect_true(gui_ui_scale_effective_percent(200, 150) == 300,
                "150 percent zoom on a 2x desktop is 300 percent of the framebuffer");
    expect_true(gui_ui_scale_effective_percent(200, 200) == 400,
                "the largest zoom on a 2x desktop reaches the 400 percent ceiling");
    expect_true(gui_ui_scale_effective_percent(100, 50) == 50,
                "the smallest zoom on a 1x desktop reaches the 50 percent floor");
    expect_true(gui_ui_scale_effective_percent(230, 110) == 253,
                "an off-grid desktop scale gives an off-grid effective scale");
    expect_true(gui_ui_scale_effective_percent(300, 200) == 400,
                "the effective scale clamps to its ceiling");
    expect_true(gui_ui_scale_effective_percent(0, 120) == 120 &&
                    gui_ui_scale_effective_percent(-5, 120) == 120,
                "an unknown desktop scale counts as 1x");
    expect_true(gui_ui_scale_effective_percent(200, 0) == 200 &&
                    gui_ui_scale_effective_percent(200, 37) == 200,
                "an invalid zoom counts as 100 percent");
    expect_true(gui_ui_scale_effective_percent(2000000000, 200) == 400,
                "a wild desktop reading cannot overflow");
    expect_true(gui_ui_scale_clamp_effective_percent(253) == 253 &&
                    gui_ui_scale_clamp_effective_percent(10) == 50 &&
                    gui_ui_scale_clamp_effective_percent(9999) == 400,
                "the effective scale keeps any in-range value and clamps the rest");

    // ui_scale_percent is what a pre-zoom build reads as the whole scale: it
    // must land on that build's 75/80-300 grid or the build discards it.
    expect_true(gui_ui_scale_legacy_percent(200) == 200,
                "an on-grid effective scale is written as itself");
    expect_true(gui_ui_scale_legacy_percent(253) == 250,
                "an off-grid effective scale snaps to the old grid");
    expect_true(gui_ui_scale_legacy_percent(400) == 300 &&
                    gui_ui_scale_legacy_percent(50) == 75,
                "an effective scale past the old range clamps into it");
    for (int p = GUI_UI_SCALE_EFFECTIVE_MIN_PERCENT;
         p <= GUI_UI_SCALE_EFFECTIVE_MAX_PERCENT; p++) {
        int legacy = gui_ui_scale_legacy_percent(p);
        if (gui_ui_scale_sanitize_percent(legacy) != legacy) {
            expect_true(0, "every effective scale is written as a value old builds accept");
            break;
        }
    }

    if (failures != 0) {
        fprintf(stderr, "%d UI scale policy assertion(s) failed\n", failures);
        return 1;
    }

    puts("UI scale policy assertions passed");
    return 0;
}
