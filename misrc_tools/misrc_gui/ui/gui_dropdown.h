/*
 * MISRC GUI - Generalized Dropdown System
 *
 * Centralized dropdown management for consistent behavior across the UI.
 * Only one dropdown can be open at a time.
 */

#ifndef GUI_DROPDOWN_H
#define GUI_DROPDOWN_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include "raylib.h"
#include <clay.h>

// Forward declaration
typedef struct gui_app gui_app_t;

//-----------------------------------------------------------------------------
// Dropdown Identifiers
//-----------------------------------------------------------------------------

#define DROPDOWN_DEVICE         "Device"
#define DROPDOWN_TRIGGER_MODE   "TriggerMode"
#define DROPDOWN_LAYOUT         "Layout"
#define DROPDOWN_LEFT_VIEW      "LeftView"
#define DROPDOWN_RIGHT_VIEW     "RightView"
#define DROPDOWN_BL_VIEW        "BlView"     /* Quad bottom-left */
#define DROPDOWN_BR_VIEW        "BrView"     /* Quad bottom-right */
#define DROPDOWN_CVBS_SYSTEM    "CvbsSystem"
#define DROPDOWN_HISTOGRAM_BINS "HistogramBins"
// Per-channel gear popover; index is the channel (0 = A, 1 = B). Registered
// here so it shares the one-open-at-a-time slot with the view dropdowns.
#define DROPDOWN_CHANNEL_GEAR   "ChannelGear"
// Right-click menu on a channel pane; index is row * 2 + side (0 = left,
// 1 = right), so it too shares the one-open-at-a-time slot.
#define DROPDOWN_PANE_MENU      "PaneMenu"

//-----------------------------------------------------------------------------
// State Management
//-----------------------------------------------------------------------------

// Open a specific dropdown (closes any other open dropdown)
// id: unique string identifier, index: numeric index for indexed dropdowns (0 if not used)
void gui_dropdown_open(const char *id, uint32_t index);

// Close all dropdowns
void gui_dropdown_close_all(void);

// Check if a specific dropdown is open
bool gui_dropdown_is_open(const char *id, uint32_t index);

// Toggle a dropdown (open if closed, close if open)
// Also closes all other dropdowns
void gui_dropdown_toggle(const char *id, uint32_t index);

//-----------------------------------------------------------------------------
// Rendering Helpers
//-----------------------------------------------------------------------------

// Get color for dropdown option based on selection and hover state
Color gui_dropdown_option_color(bool is_selected, bool is_hovered);

// Convert Color to Clay_Color
static inline Clay_Color gui_dropdown_to_clay(Color c) {
    return (Clay_Color){ c.r, c.g, c.b, c.a };
}

// Create Clay_String from C string
static inline Clay_String gui_dropdown_string(const char *str) {
    return (Clay_String){ .isStaticallyAllocated = false,
                          .length = (int32_t)strlen(str), .chars = str };
}

//-----------------------------------------------------------------------------
// Interaction Handling
//-----------------------------------------------------------------------------

// Handle all dropdown clicks for current frame
// Call once per frame after rendering, when mouse button is pressed
// Returns true if a dropdown consumed the click
bool gui_dropdown_handle_click(gui_app_t *app);

//-----------------------------------------------------------------------------
// Panel Changes
//-----------------------------------------------------------------------------

// Change a channel row's panels under panel_config_lock, logging a CVBS
// preview on/off transition. ch is the row (0 = A, 1 = B); right picks the
// right-hand panel. Used by the sidebar dropdowns and the pane context menu.
void gui_dropdown_set_pane_split(gui_app_t *app, int ch, bool split);
// Layout: 0 Single, 1 Split, 2 Quad, 3 Quad Full (panel_config_set_layout).
void gui_dropdown_set_pane_layout(gui_app_t *app, int ch, int layout);
void gui_dropdown_set_pane_view(gui_app_t *app, int ch, bool right, int view_type);
void gui_dropdown_set_pane_source(gui_app_t *app, int ch, bool right, int source);

#endif // GUI_DROPDOWN_H
