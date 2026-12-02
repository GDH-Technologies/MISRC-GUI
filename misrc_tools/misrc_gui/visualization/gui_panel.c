/*
 * MISRC GUI - Panel Abstraction Implementation
 *
 * Provides render dispatch and state management for panel views.
 * This file orchestrates panel rendering by delegating to specialized
 * panel render functions in their respective modules.
 */

#include "gui_panel.h"
#include "../input/gui_preview_v4l2.h"
#include "panel_interface.h"
#include "../core/gui_app.h"
#include "../net/gui_monitor_video_client.h"
#include "gui_oscilloscope.h"
#include "gui_fft.h"
#include "gui_spectrogram.h"
#include "../signal/gui_demod.h"
#include "../ui/gui_ui.h"
#include "../net/gui_net.h"
#include "gui_popout.h"
#include "../net/gui_monitor_transport.h"
#include "../net/gui_remote_display.h"
#include "gui_text.h"
#include <math.h>
#include <stdio.h>

//-----------------------------------------------------------------------------
// View Type Names (for UI dropdowns)
//-----------------------------------------------------------------------------

static const char* s_view_names[] = {
    [PANEL_VIEW_WAVEFORM] = "Waveform",
    [PANEL_VIEW_FFT] = "FFT",
    [PANEL_VIEW_CVBS] = "Video",
    [PANEL_VIEW_HISTOGRAM] = "Histogram",  // Mode: Amplitude / Parade (RGB, 2026-11-26)
    [PANEL_VIEW_WATERFALL] = "Waterfall",
    [PANEL_VIEW_SPECTROGRAPH] = "Spectro",
    [PANEL_VIEW_DEMOD] = "Radio",          // was "Demod" (2026-11-26)
    [PANEL_VIEW_VECTORSCOPE] = "Vector",
    [PANEL_VIEW_WFM] = "WFM",
    [PANEL_VIEW_HIFI] = "HiFi",
    [PANEL_VIEW_PREVIEW] = "Preview",
};

float panel_gear_offset_x(panel_view_type_t type) {
    // Title positions and strings as each view draws them (FONT_SIZE_OSC_LABEL).
    float title_x;
    float title_w;
    switch (type) {
        case PANEL_VIEW_WAVEFORM:
            title_x = 8;
            title_w = fmaxf((float)gui_text_measure("CH A", FONT_SIZE_OSC_LABEL),
                            (float)gui_text_measure("CH B", FONT_SIZE_OSC_LABEL));
            break;
        case PANEL_VIEW_HISTOGRAM:
            title_x = 8;
            title_w = (float)gui_text_measure("Histogram", FONT_SIZE_OSC_LABEL);
            break;
        case PANEL_VIEW_DEMOD:
            title_x = 6;
            title_w = (float)gui_text_measure("Demod", FONT_SIZE_OSC_LABEL);
            break;
        default:
            return 58.0f;
    }
    return title_x + ceilf(title_w) + PANEL_GEAR_GAP;
}

Rectangle gui_panel_aspect_fit(Rectangle bounds, float aspect) {
    float display_aspect = bounds.width / bounds.height;
    float draw_w, draw_h;
    if (display_aspect > aspect) {
        // Height limited
        draw_h = bounds.height;
        draw_w = bounds.height * aspect;
    } else {
        // Width limited
        draw_w = bounds.width;
        draw_h = bounds.width / aspect;
    }
    return (Rectangle){ bounds.x + (bounds.width - draw_w) * 0.5f,
                        bounds.y + (bounds.height - draw_h) * 0.5f,
                        draw_w, draw_h };
}

// View picker order (harrypm 2026-11-25: HiFi right under Video). Ids stay
// as they are (saved settings / flags use names; tables use ids).
panel_view_type_t panel_view_menu_order(int index) {
    static const panel_view_type_t order[PANEL_VIEW_COUNT] = {
        // harrypm 2026-11-26: Vector and WFM under HiFi.
        PANEL_VIEW_WAVEFORM, PANEL_VIEW_FFT, PANEL_VIEW_CVBS, PANEL_VIEW_HIFI,
        PANEL_VIEW_VECTORSCOPE, PANEL_VIEW_WFM, PANEL_VIEW_HISTOGRAM,
        PANEL_VIEW_WATERFALL, PANEL_VIEW_SPECTROGRAPH, PANEL_VIEW_DEMOD,
        // GDH: the fork's USB Preview view sorts last (Reece, 2026-12-01).
        PANEL_VIEW_PREVIEW,
    };
    return (index >= 0 && index < PANEL_VIEW_COUNT) ? order[index] : PANEL_VIEW_WAVEFORM;
}

const char* panel_view_type_name(panel_view_type_t type) {
    if (type < PANEL_VIEW_COUNT) return s_view_names[type];
    return "Unknown";
}

bool panel_view_type_available(panel_view_type_t type) {
    switch (type) {
        case PANEL_VIEW_WAVEFORM:
        case PANEL_VIEW_CVBS:
        case PANEL_VIEW_HISTOGRAM:
        case PANEL_VIEW_VECTORSCOPE:
        case PANEL_VIEW_WFM:
        case PANEL_VIEW_HIFI:
            return true;
        case PANEL_VIEW_FFT:
            return gui_fft_available();
        case PANEL_VIEW_SPECTROGRAPH:
            return gui_spectrogram_available();
        case PANEL_VIEW_WATERFALL:
            return false;   // Legacy: merged into Spectro (Dir: Vertical); not listed
        case PANEL_VIEW_DEMOD:
            return gui_demod_available();
        case PANEL_VIEW_PREVIEW:
            return gui_preview_supported();
        default:
            return false;
    }
}

//-----------------------------------------------------------------------------
// View State Management
//-----------------------------------------------------------------------------

void* panel_create_view_state(panel_view_type_t type) {
    // Use vtable factory if registered (all panel types should use this path)
    const panel_vtable_t *vtable = panel_get_vtable(type);
    if (vtable && vtable->create) {
        return vtable->create();
    }

    // Fallback for panels without vtable (should not be reached)
    return NULL;
}

void panel_destroy_view_state(panel_view_type_t type, void *state) {
    if (!state) return;

    // Use vtable destroy if registered (handles proper cleanup)
    const panel_vtable_t *vtable = panel_get_vtable(type);
    if (vtable && vtable->destroy) {
        vtable->destroy(state);
    }
}

void panel_clear_view_state(panel_view_type_t type, void *state) {
    if (!state) return;

    // Use vtable clear if registered
    const panel_vtable_t *vtable = panel_get_vtable(type);
    if (vtable && vtable->clear) {
        vtable->clear(state);
    }
}

//-----------------------------------------------------------------------------
// Channel Panel Rendering (Main Entry Point)
//-----------------------------------------------------------------------------

bool panel_view_type_has_source(panel_view_type_t type) {
    return type != PANEL_VIEW_DEMOD && type != PANEL_VIEW_PREVIEW;
}

// The channel a panel's renderer and click handler are told about: its data
// source, so the label, colour and default trigger follow the data. Preview
// has no source and keeps the row, which its gear check keys on.
static int panel_render_channel(panel_view_type_t type, int row, int source) {
    return panel_view_type_has_source(type) ? source : row;
}

static Color panel_channel_color(int channel) {
    return (channel == 0) ? COLOR_CHANNEL_A : COLOR_CHANNEL_B;
}

static void render_single_panel_impl(gui_app_t *app, int channel,
                                      panel_view_type_t type, void *state,
                                      Rectangle bounds, Color color);

// Grid slot: a popped-out slot shows its placeholder; others render and
// get the pop-out corner button (gui_popout.c). The slot is (row, side);
// data_ch is the pane's source channel (GDH per-pane source).
static void render_single_panel(gui_app_t *app, int channel, int side, int data_ch,
                                 panel_view_type_t type, void *state,
                                 Rectangle bounds, Color color) {
    if (gui_popout_is_open(channel, side)) {
        gui_popout_draw_placeholder(channel, side, bounds, panel_view_type_name(type));
        return;
    }
    render_single_panel_impl(app, data_ch, type, state, bounds, color);
    // Pop-out button (desktop) or full-screen button (mobile / no GLFW).
    // Hidden with the panel's OSD by its double-click (harrypm 2026-11-26).
    const panel_vtable_t *vt = panel_get_vtable(type);
    const bool chrome_hidden = vt && vt->chrome_hidden && state && vt->chrome_hidden(state);
    if (app->settings.net_mode != GUI_NET_MODE_MONITOR_CLIENT && !chrome_hidden)
        gui_popout_draw_button(channel, side, bounds);
    else
        gui_popout_draw_button(channel, side, (Rectangle){ 0 });   // no button, no stale hit box
}

void panel_render_popout(gui_app_t *app, int channel, int side, Rectangle bounds) {
    channel_panel_config_t *config = channel ? &app->panel_config_b : &app->panel_config_a;
    const panel_view_type_t type = side ? config->right_view : config->left_view;
    void *state = side ? config->right_state : config->left_state;
    const int data_ch = panel_render_channel(type, channel,
                                             side ? config->right_source : config->left_source);
    render_single_panel_impl(app, data_ch, type, state, bounds, panel_channel_color(data_ch));
}

// Helper: Render a single panel using vtable dispatch
static void render_single_panel_impl(gui_app_t *app, int channel,
                                      panel_view_type_t type, void *state,
                                      Rectangle bounds, Color color) {
    /* M-Client reuses the EXACT Local/Harry Waveform + FFT render vtables,
     * phosphor accumulation, grid, trigger lines, zoom and overlays.
     * Only reduced Zstd/float32 display data comes across the network. */
    if(app->settings.net_mode == GUI_NET_MODE_MONITOR_CLIENT) {
        if(type == PANEL_VIEW_CVBS) {
            gui_monitor_video_client_draw((unsigned)channel,bounds);
            return;
        }
        if(type != PANEL_VIEW_WAVEFORM && type != PANEL_VIEW_FFT) {
            DrawRectangleRec(bounds,COLOR_PANEL_BG);
            /* gui_text_draw = the app's Inter font; raw raylib DrawText would
             * render the built-in bitmap font (the placeholder font that was
             * asked to be removed entirely). */
            gui_text_draw("Monitor & Remote: only Waveform/FFT preview available",
                     bounds.x+12,bounds.y+15,14,COLOR_TEXT_DIM);
            return;
        }
        /* Static scratch: 49 KiB per snapshot, not allocated on every draw. */
        static gui_rd_frame_t frame;
        bool valid=gui_monitor_client_connected() && gui_rd_client_snapshot(&frame);
        if(!valid || !state || channel >= (int)frame.channels) {
            DrawRectangleRec(bounds,COLOR_PANEL_BG);
            gui_text_draw("Waiting for Server preview...",
                     bounds.x+12,bounds.y+15,14,COLOR_TEXT_DIM);
            return;
        }
        if(type==PANEL_VIEW_FFT)
            gui_fft_remote_apply_float(state,frame.ch[channel].fft,
                GUI_RD_BINS,frame.sample_rate,frame.sequence);
        else {
            gui_waveform_remote_apply_points(state,&frame.ch[channel],frame.sequence);
            gui_waveform_remote_publish_config(state,channel);
        }
    }
    const panel_vtable_t *vtable = panel_get_vtable(type);

    // A capture without channel B (RF B off on a two-card CXADC rig, a
    // single-ADC device) feeds B-sourced panes nothing, and Demod needs B as
    // its Q; say so instead of drawing a frozen trace. Preview reads V4L2.
    bool needs_b = (type == PANEL_VIEW_DEMOD) ||
                   (channel == 1 && type != PANEL_VIEW_PREVIEW);
    if (needs_b && app->is_capturing && !app->capture_has_channel_b) {
        DrawRectangleRec(bounds, (Color){20, 20, 20, 255});
        DrawRectangleLinesEx(bounds, 1, (Color){60, 60, 60, 255});
        const char *msg = "CH B not captured";
        int w = MeasureText(msg, 14);
        DrawText(msg, (int)(bounds.x + bounds.width/2 - w/2),
                 (int)(bounds.y + bounds.height/2 - 7), 14, COLOR_TEXT_DIM);
        return;
    }

    if (vtable && vtable->render) {
        vtable->render(state, app, channel, bounds, color);

        // Render overlay if present
        if (vtable->render_overlay) {
            vtable->render_overlay(state, bounds);
        }
    } else {
        // No vtable - draw placeholder
        DrawRectangleRec(bounds, (Color){20, 20, 20, 255});
        DrawRectangleLinesEx(bounds, 1, (Color){60, 60, 60, 255});
        const char *name = panel_view_type_name(type);
        int w = gui_text_measure(name, 14);
        gui_text_draw(name, bounds.x + bounds.width/2 - w/2,
                 bounds.y + bounds.height/2 - 7, 14, COLOR_TEXT_DIM);
    }
}

void render_channel_panels(gui_app_t *app, int channel,
                           float x, float y, float width, float height,
                           Color channel_color) {
    (void)channel_color;  // each panel takes its own channel's colour

    // Get the config for this channel
    channel_panel_config_t *config = (channel == 0)
        ? &app->panel_config_a
        : &app->panel_config_b;
    int left_ch = panel_render_channel(config->left_view, channel, config->left_source);
    int right_ch = panel_render_channel(config->right_view, channel, config->right_source);

    if (!config->split) {
        // Single panel - render at full width
        Rectangle bounds = {x, y, width, height};
        config->left_bounds = bounds;
        config->right_bounds = (Rectangle){0, 0, 0, 0};

        render_single_panel(app, channel, 0, left_ch, config->left_view,
                           config->left_state, bounds, panel_channel_color(left_ch));
    } else {
        // Split panels - divide width between left and right
        float half_width = width / 2.0f;
        float divider_x = x + half_width;

        // Cache bounds for click handling
        Rectangle left_bounds = {x, y, half_width - 1, height};
        Rectangle right_bounds = {divider_x + 2, y, half_width - 3, height};
        config->left_bounds = left_bounds;
        config->right_bounds = right_bounds;

        // Left panel
        render_single_panel(app, channel, 0, left_ch, config->left_view,
                           config->left_state, left_bounds, panel_channel_color(left_ch));

        // Divider line
        DrawLineEx((Vector2){divider_x, y}, (Vector2){divider_x, y + height},
                   2.0f, COLOR_GRID_MAJOR);

        // Right panel
        render_single_panel(app, channel, 1, right_ch, config->right_view,
                           config->right_state, right_bounds, panel_channel_color(right_ch));
    }
}

//-----------------------------------------------------------------------------
// Panel Configuration Helpers
//-----------------------------------------------------------------------------

void panel_config_init_default(channel_panel_config_t *config) {
    config->split = false;
    config->left_view = PANEL_VIEW_WAVEFORM;
    config->right_view = PANEL_VIEW_FFT;
    config->left_cached_view = PANEL_VIEW_COUNT;
    config->left_cached_state = NULL;
    config->right_cached_view = PANEL_VIEW_COUNT;
    config->right_cached_state = NULL;
    // Create initial state for the default left view
    config->left_state = panel_create_view_state(config->left_view);
    // Right state only created when split mode is enabled
    config->right_state = NULL;
}

void panel_config_cleanup(channel_panel_config_t *config) {
    if (config->left_state) {
        panel_destroy_view_state(config->left_view, config->left_state);
        config->left_state = NULL;
    }
    if (config->left_cached_state) {
        panel_destroy_view_state(config->left_cached_view,
                                 config->left_cached_state);
        config->left_cached_state = NULL;
    }
    if (config->right_state) {
        panel_destroy_view_state(config->right_view, config->right_state);
        config->right_state = NULL;
    }
    if (config->right_cached_state) {
        panel_destroy_view_state(config->right_cached_view,
                                 config->right_cached_state);
        config->right_cached_state = NULL;
    }
}

// Switch a panel slot to a new view through the ONE-SLOT state cache: the
// current live state is PARKED (not destroyed) so switching back to its
// view restores it instantly - the video panel keeps its decoder sync
// lock and system selection, the waveform keeps its zoom (user report
// 2026-10-20: switching panel modes lost sync and reset the system to
// PAL). A switch to any different view evicts the parked state. A parked
// panel is neither rendered nor processed; its decoder resumes on restore
// (one stream-jump relock, far cheaper than a full re-acquisition - the
// levels, rate calibration and SECAM calibration all persist).
static void panel_slot_switch_view(panel_view_type_t *view, void **state,
                                   panel_view_type_t *cached_view,
                                   void **cached_state,
                                   panel_view_type_t new_view,
                                   bool create_state) {
    if (*view == new_view) return;
    if (*cached_state && *cached_view == new_view) {
        // Switching back: restore the parked state, park the current one.
        void *restored = *cached_state;
        *cached_state = *state;
        *cached_view = *view;
        *state = restored;
        *view = new_view;
        return;
    }
    // A different view: evict whatever is parked, park the current state,
    // create the new view's state (or leave NULL for the un-split right
    // slot, which only materialises on set_split).
    if (*cached_state) {
        panel_destroy_view_state(*cached_view, *cached_state);
        *cached_state = NULL;
    }
    *cached_view = *view;
    *cached_state = *state;
    *view = new_view;
    *state = create_state ? panel_create_view_state(new_view) : NULL;
}

// The legacy Waterfall id opens Spectro (no Waterfall panel is registered).
static panel_view_type_t panel_view_resolve(panel_view_type_t type) {
    return type == PANEL_VIEW_WATERFALL ? PANEL_VIEW_SPECTROGRAPH : type;
}

void panel_config_set_left_view(channel_panel_config_t *config, panel_view_type_t type) {
    type = panel_view_resolve(type);
    panel_slot_switch_view(&config->left_view, &config->left_state,
                           &config->left_cached_view,
                           &config->left_cached_state,
                           type, true);
}

void panel_config_set_right_view(channel_panel_config_t *config, panel_view_type_t type) {
    type = panel_view_resolve(type);
    panel_slot_switch_view(&config->right_view, &config->right_state,
                           &config->right_cached_view,
                           &config->right_cached_state,
                           type, config->split);
}

void panel_config_set_split(channel_panel_config_t *config, bool split) {
    if (config->split == split) return;

    config->split = split;

    if (split) {
        // Entering split mode: restore the parked right state when it is
        // the right view's own (else create fresh).
        if (config->right_cached_state
            && config->right_cached_view == config->right_view) {
            config->right_state = config->right_cached_state;
            config->right_cached_state = NULL;
        } else {
            config->right_state = panel_create_view_state(config->right_view);
        }
    } else {
        // Leaving split mode: PARK the right state instead of destroying
        // it, so re-splitting restores the live decoders.
        if (config->right_state) {
            if (config->right_cached_state) {
                panel_destroy_view_state(config->right_cached_view,
                                         config->right_cached_state);
            }
            config->right_cached_view = config->right_view;
            config->right_cached_state = config->right_state;
        }
        config->right_state = NULL;
    }
}

void panel_config_set_source(channel_panel_config_t *config, bool right, int source) {
    source = (source == 1) ? 1 : 0;
    int *slot = right ? &config->right_source : &config->left_source;
    if (*slot == source) return;
    *slot = source;

    // Fresh state: FFT averaging, waveform persistence and video decoders
    // must not carry the other channel's history into this one.
    panel_view_type_t type = right ? config->right_view : config->left_view;
    void **state = right ? &config->right_state : &config->left_state;
    if (*state) {
        panel_destroy_view_state(type, *state);
        *state = NULL;
    }
    if (!right || config->split) {
        *state = panel_create_view_state(type);
    }
}

int panel_config_source(const channel_panel_config_t *config, bool right) {
    return right ? config->right_source : config->left_source;
}

//-----------------------------------------------------------------------------
// Unified Panel Click Handling
//-----------------------------------------------------------------------------

// Helper: Try vtable click handler for a panel
static bool try_panel_click(gui_app_t *app, int channel, panel_view_type_t type,
                            void *state, Rectangle bounds, Vector2 mouse_pos) {
    // First check if click is within bounds
    if (!CheckCollisionPointRec(mouse_pos, bounds)) {
        return false;
    }

    // Try vtable handler
    // Note: state may be NULL for panels like CVBS that store state on gui_app_t
    // Individual handlers must check for NULL state if they need it
    const panel_vtable_t *vtable = panel_get_vtable(type);
    if (vtable && vtable->handle_click) {
        return vtable->handle_click(state, app, channel, mouse_pos, bounds);
    }

    return false;
}

bool panel_handle_all_clicks(gui_app_t *app, Vector2 mouse_pos) {
    if (!app || app->settings_panel_open) return false;

    // Process both channels
    for (int ch = 0; ch < 2; ch++) {
        channel_panel_config_t *config = (ch == 0)
            ? &app->panel_config_a
            : &app->panel_config_b;

        // Pop-out button / popped placeholder first; a popped panel gets
        // its input in its own window (gui_popout.c).
        if (gui_popout_handle_grid_click(app, ch, 0, mouse_pos, config->left_bounds)) return true;
        if (config->split &&
            gui_popout_handle_grid_click(app, ch, 1, mouse_pos, config->right_bounds)) return true;

        // Try left panel
        if (!gui_popout_is_open(ch, 0) &&
            try_panel_click(app,
                            panel_render_channel(config->left_view, ch, config->left_source),
                            config->left_view, config->left_state,
                            config->left_bounds, mouse_pos)) {
            return true;
        }

        // Try right panel if in split mode
        if (config->split && !gui_popout_is_open(ch, 1)) {
            if (try_panel_click(app,
                                panel_render_channel(config->right_view, ch, config->right_source),
                                config->right_view, config->right_state,
                                config->right_bounds, mouse_pos)) {
                return true;
            }
        }
    }

    return false;
}

//-----------------------------------------------------------------------------
// Unified Panel Scroll Handling
//-----------------------------------------------------------------------------

// Helper: Try vtable scroll handler for a panel
static bool try_panel_scroll(panel_view_type_t type, void *state,
                              Rectangle bounds, float delta) {
    // First check if mouse is within bounds
    Vector2 mouse = gui_ui_get_mouse_position();
    if (!CheckCollisionPointRec(mouse, bounds)) {
        return false;
    }

    // Try vtable handler
    const panel_vtable_t *vtable = panel_get_vtable(type);
    if (vtable && vtable->handle_scroll) {
        return vtable->handle_scroll(state, delta, bounds);
    }

    return false;
}

bool panel_handle_all_scrolls(gui_app_t *app, float delta) {
    if (!app || app->settings_panel_open || delta == 0.0f) return false;
    if (gui_popout_fullscreen_scroll(app, delta)) return true;   // full-screen panel

    // Process both channels
    for (int ch = 0; ch < 2; ch++) {
        channel_panel_config_t *config = (ch == 0)
            ? &app->panel_config_a
            : &app->panel_config_b;

        // Try left panel (a popped panel scrolls in its own window)
        if (!gui_popout_is_open(ch, 0) &&
            try_panel_scroll(config->left_view, config->left_state,
                              config->left_bounds, delta)) {
            return true;
        }

        // Try right panel if in split mode
        if (config->split && !gui_popout_is_open(ch, 1)) {
            if (try_panel_scroll(config->right_view, config->right_state,
                                  config->right_bounds, delta)) {
                return true;
            }
        }
    }

    return false;
}
