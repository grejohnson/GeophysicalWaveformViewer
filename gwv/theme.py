# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
theme.py — Central color theme (dark / light) for GWV.

Single source of truth for every color in the application.  Token
vocabulary derives from the Phase 0 audit (theme_audit/theme_audit.md,
1,032/1,032 occurrences classified).  DARK values are the verbatim
pre-refactor palette (GitHub-dark); LIGHT values are GitHub-light-derived
with plot-facing colors darkened to ≥4.5:1 contrast on pure white
(BG_CANVAS light is pure #ffffff — SSA does not accept dark figures).

Usage:
    from gwv import theme
    theme.get("BG_PANEL")            # "#161b22" (dark) / "#f6f8fa" (light)
    theme.rgba("REGION_REF_BRUSH")   # (255, 215, 50, 28) / (180, 140, 0, 70)
    theme.hover("#238636")           # solid pre-blended hover color
    theme.colors()                   # active trace palette (list of hex)
    theme.set_theme("light")         # switch + persist + emit bus.changed

The `bus.changed` signal fires with the new theme name; app.py re-applies
the QPalette/global stylesheets, dialogs re-style themselves.

Persistence: ~/.config/gwv/settings.json  {"theme": "dark"|"light"}
(same convention as ~/.config/gwv/presets.json).
"""
import json
import os

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor, QPalette

_SETTINGS_FILE = os.path.expanduser("~/.config/gwv/settings.json")

# ═════════════════════════════════════════════════════════════════════════════
# Token tables.  Hex tokens are "#rrggbb" strings; translucent tokens are
# (r, g, b, a) tuples (use theme.rgba()).  Keep DARK verbatim — it is the
# reference appearance.
# ═════════════════════════════════════════════════════════════════════════════

DARK = {
    # ── Chrome ────────────────────────────────────────────────────────────
    "BG_WINDOW":              "#0d1117",
    "BG_CANVAS":              "#0d1117",
    "BG_PANEL":               "#161b22",
    "BG_INPUT":               "#21262d",
    "BG_TABLE":               "#21262d",
    "BG_ALT_ROW":             "#1c2129",
    "BG_HOVER":               "#2d333b",
    "BG_INVALID":             "#6e1b1b",
    "BORDER":                 "#30363d",
    "BORDER_SUBTLE":          "#444c56",
    "OUTLINE":                "#000000",   # hard 1px outlines (buttons, entries, section boxes)
    "FG_TEXT":                "#cdd9e5",
    "FG_DIM":                 "#8b949e",
    "FG_DISABLED":            "#6e7681",
    "MENU_ITEM_DISABLED":     "#484f58",
    "ACCENT":                 "#1f6feb",
    "ACCENT_LIGHT":           "#58a6ff",
    "ACCENT_HOVER":           "#388bfd",
    "SUCCESS":                "#238636",
    "SUCCESS_HOVER":          "#2ea043",
    "DANGER":                 "#da3633",
    "DANGER_DARK":            "#b62324",
    "DANGER_HOVER":           "#cf222e",
    "WARNING":                "#e3b341",
    "FG_ERROR":               "#ff7b72",
    "SCROLLBAR_HANDLE":       "#30363d",
    "SCROLLBAR_HANDLE_HOVER": "#484f58",
    "SCROLLBAR_HANDLE_BORDER": "#000000",
    "EVENT_BAR_OUTLINE":      "#ffffff",
    "FG_DB":                  "#56d364",
    "FG_SESSION":             "#f0dc3c",
    "BTN_PREFERRED_BG":       "#3d2b00",
    "BTN_PREFERRED_FG":       "#f0dc3c",
    "BTN_PREFERRED_HOVER":    "#4a3500",
    "EVENT_CARD_ACTIVE":      "#f0dc3c",
    "PICK_MODE_ACTIVE":       "#f0dc3c",
    "ZOOM_MODE_ACTIVE":       "#f78166",

    # ── Plot chrome ───────────────────────────────────────────────────────
    "AXIS_PEN":               "#30363d",
    "AXIS_TEXT":              "#8b949e",
    "LANE_SEPARATOR":         "#30363d",
    "RULER_BAR":              "#555e6a",
    "RULER_FILTER_LABEL":     (255, 255, 255, 90),
    "GRID":                   "#30363d",

    # ── Cursors, regions, overlays ────────────────────────────────────────
    "CURSOR_CROSSHAIR":       "#ffffff",
    "CURSOR_REF":             "#f0dc3c",
    "REGION_DUAL_PEN":        "#ffffff",     # width 3, brush fully transparent
    "REGION_SELECT":          (255, 220, 60, 50),
    "REGION_REF_BRUSH":       (255, 215, 50, 28),
    "REGION_REF_PEN":         (255, 215, 50, 140),
    "REGION_SGRAM_BORDER":    "#f0dc3c",     # fill transparent both modes
    "ANIM_REGION_BRUSH":      (100, 200, 255, 40),
    "ANIM_REGION_PEN":        (100, 200, 255, 120),

    # ── Picks ─────────────────────────────────────────────────────────────
    "PICK_LINE":              "#ffffff",
    "PICK_LABEL_FG":          "#000000",
    "PICK_LABEL_BG":          "#ffffff",
    "PICK_ASSOC_ACTIVE":      (255, 220, 60, 160),
    "PICK_ASSOC_OTHER":       (100, 160, 255, 140),
    "PICK_UNASSOC":           (255, 100, 100, 140),
    "DELTIM_BAND_ACTIVE":     (255, 220, 60, 60),
    "DELTIM_BAND_OTHER":      (100, 160, 255, 50),
    "DELTIM_BAND_UNASSOC":    (255, 100, 100, 50),
    "DELTIM_BAND_DEFAULT":    (255, 255, 255, 50),
    "DELTIM_BAND_EDGE":       "#ffffff",
    "DELTIM_ADJUST_EDGE":     "#00ff88",

    # ── Map / focal ───────────────────────────────────────────────────────
    "MAP_WATER":              "#0a1a2e",
    "MAP_LAND_FILL":          "#1e3020",
    "MAP_COAST":              "#4a7a4a",
    "MAP_EVENT":              "#f0dc3c",
    "MAP_PREVIEW_EVENT":      "#ff6b6b",
    "MAP_MEASURE":            "#f0dc3c",
    "MAP_MEASURE_BG":         "#3d2b00",
    "FOCAL_BG":               "#161b22",
    "FOCAL_COMPRESSION":      "#da3633",
    "FOCAL_DILATATION":       "#cdd9e5",
    "FOCAL_EDGE":             "#cdd9e5",
    "FOCAL_P_AXIS":           "#56d364",
    "FOCAL_T_AXIS":           "#ff7b72",

    # ── FK / array / polarization / PSD ───────────────────────────────────
    "FK_PEAK_OUTLINE":            "#000000",
    "FK_AXIS_HAIRLINE":           "#484f58",
    "FK_ELLIPSE":                 "#444c56",
    "FK_SPEED_RING_SUBACOUSTIC":  "#ff7b72",
    "FK_SPEED_RING_COLD":         "#f0dc3c",
    "FK_SPEED_RING_AMBIENT":      "#56d364",
    "FK_SPEED_RING_THERMO":       "#cdd9e5",
    "FK_SPEED_RING_RG":           "#79c0ff",
    "FK_SPEED_RING_LG":           "#56d364",
    "FK_SPEED_RING_SG":           "#ffa657",
    "FK_SPEED_RING_PG":           "#f0dc3c",
    "FK_SPEED_RING_PN":           "#ff7b72",
    "BAZ_SCATTER":                "#ffa657",
    "BAZ_MARKER":                 "#f47067",
    "SLOWNESS_SCATTER":           "#79c0ff",
    "SLOWNESS_REF_LINE":          "#f78166",
    "ROSE_GRID_PEN":              "#30363d",
    "ROSE_GRID_PEN_STRONG":       "#8b949e",
    "ROSE_CARDINAL_TEXT":         "#8b949e",
    "ROSE_FILL_LINE":             "#58a6ff",
    "ROSE_FILL_BRUSH":            (88, 166, 255, 60),
    "TRACE_VEL_LINE":             "#58a6ff",
    "VELREF_LINE":                "#6e7681",
    "SEMBLANCE_LINE":             "#7ee787",
    "POL_ENVELOPE":               "#cdd9e5",
    "POL_RADIAL":                 "#d2a8ff",
    "POL_RECTILINEARITY":         "#58a6ff",
    "POL_PLANARITY":              "#7ee787",
    "POL_INCIDENCE":              "#f0883e",
    "HODOGRAM_TRACE":             (150, 220, 255, 180),
    "HODOGRAM_AXIS":              (255, 215, 50, 200),
    "HODOGRAM_3D_GRID":           (50, 60, 70, 100),
    "PSD_CURVE":                  "#79c0ff",
    "PSD_CURVE_LOCKED_NEW":       "#ff7b72",
    "PSD_MICROBAROM_MARKER":      "#d2a8ff",
    "NOISE_MODEL_PETERSON":       "#666666",
    "NOISE_MODEL_BOWMAN_LO":      "#ff7b72",
    "NOISE_MODEL_BOWMAN_HI":      "#ffa657",
    "RESP_AMP_CURVE":             "#79c0ff",
    "RESP_PHASE_CURVE":           "#56d364",

    # ── Colormap names (mode-independent) ─────────────────────────────────
    "SGRAM_COLORMAP":             "viridis",
    "FK_HEATMAP_COLORMAP":        "turbo",
}

LIGHT = {
    # ── Chrome ────────────────────────────────────────────────────────────
    "BG_WINDOW":              "#ffffff",
    "BG_CANVAS":              "#ffffff",   # pure white — SSA figures
    "BG_PANEL":               "#f6f8fa",
    "BG_INPUT":               "#eaeef2",
    "BG_TABLE":               "#ffffff",
    "BG_ALT_ROW":             "#f6f8fa",
    "BG_HOVER":               "#e7ebef",
    "BG_INVALID":             "#ffd7d5",
    "BORDER":                 "#d0d7de",
    "BORDER_SUBTLE":          "#afb8c1",
    "OUTLINE":                "#000000",   # hard 1px outlines (buttons, entries, section boxes)
    "FG_TEXT":                "#1f2328",
    "FG_DIM":                 "#57606a",
    "FG_DISABLED":            "#8c959f",
    "MENU_ITEM_DISABLED":     "#a8b1ba",
    "ACCENT":                 "#0969da",
    "ACCENT_LIGHT":           "#0550ae",   # "lighter" accent role = darker on white
    "ACCENT_HOVER":           "#0860ca",
    "SUCCESS":                "#1a7f37",
    "SUCCESS_HOVER":          "#116329",
    "DANGER":                 "#cf222e",
    "DANGER_DARK":            "#a40e26",
    "DANGER_HOVER":           "#a40e26",
    "WARNING":                "#9a6700",
    "FG_ERROR":               "#cf222e",
    "SCROLLBAR_HANDLE":       "#c6cdd5",
    "SCROLLBAR_HANDLE_HOVER": "#afb8c1",
    "SCROLLBAR_HANDLE_BORDER": "#afb8c1",
    "EVENT_BAR_OUTLINE":      "#d0d7de",
    "FG_DB":                  "#1a7f37",
    "FG_SESSION":             "#9a6700",
    "BTN_PREFERRED_BG":       "#fff8c5",
    "BTN_PREFERRED_FG":       "#9a6700",
    "BTN_PREFERRED_HOVER":    "#ffec9e",
    "EVENT_CARD_ACTIVE":      "#9a6700",
    "PICK_MODE_ACTIVE":       "#d4a72c",   # black text both modes
    "ZOOM_MODE_ACTIVE":       "#bc4c00",   # white text in light mode

    # ── Plot chrome ───────────────────────────────────────────────────────
    "AXIS_PEN":               "#6e7781",   # darker than UI border — must print
    "AXIS_TEXT":              "#424a53",
    "LANE_SEPARATOR":         "#d8dee4",
    "RULER_BAR":              "#6e7781",
    "RULER_FILTER_LABEL":     (0, 0, 0, 90),
    "GRID":                   "#c6cdd5",

    # ── Cursors, regions, overlays (alphas re-tuned for white) ───────────
    "CURSOR_CROSSHAIR":       "#1f2328",
    "CURSOR_REF":             "#b08800",
    "REGION_DUAL_PEN":        "#1f2328",
    "REGION_SELECT":          (255, 190, 0, 60),
    "REGION_REF_BRUSH":       (180, 140, 0, 70),   # 35 was near-invisible on white
    "REGION_REF_PEN":         (160, 120, 0, 160),
    "REGION_SGRAM_BORDER":    "#b08800",
    "ANIM_REGION_BRUSH":      (9, 105, 218, 30),
    "ANIM_REGION_PEN":        (9, 105, 218, 130),

    # ── Picks ─────────────────────────────────────────────────────────────
    "PICK_LINE":              "#000000",
    "PICK_LABEL_FG":          "#1f2328",
    "PICK_LABEL_BG":          "#e7ebef",
    "PICK_ASSOC_ACTIVE":      (212, 167, 44, 170),
    "PICK_ASSOC_OTHER":       (9, 105, 218, 120),
    "PICK_UNASSOC":           (207, 34, 46, 120),
    "DELTIM_BAND_ACTIVE":     (180, 140, 0, 70),
    "DELTIM_BAND_OTHER":      (9, 105, 218, 50),
    "DELTIM_BAND_UNASSOC":    (207, 34, 46, 50),
    "DELTIM_BAND_DEFAULT":    (0, 0, 0, 40),
    "DELTIM_BAND_EDGE":       "#1f2328",
    "DELTIM_ADJUST_EDGE":     "#00994d",

    # ── Map / focal ───────────────────────────────────────────────────────
    "MAP_WATER":              "#d9e8f5",
    "MAP_LAND_FILL":          "#e4efe4",
    "MAP_COAST":              "#3d6b3d",
    "MAP_EVENT":              "#bf8700",
    "MAP_PREVIEW_EVENT":      "#cf222e",
    "MAP_MEASURE":            "#9a6700",
    "MAP_MEASURE_BG":         "#fff8c5",
    "FOCAL_BG":               "#ffffff",   # pure white for beachball export
    "FOCAL_COMPRESSION":      "#cf222e",
    "FOCAL_DILATATION":       "#ffffff",
    "FOCAL_EDGE":             "#1f2328",
    "FOCAL_P_AXIS":           "#1a7f37",
    "FOCAL_T_AXIS":           "#cf222e",

    # ── FK / array / polarization / PSD ───────────────────────────────────
    "FK_PEAK_OUTLINE":            "#000000",
    "FK_AXIS_HAIRLINE":           "#afb8c1",
    "FK_ELLIPSE":                 "#57606a",
    "FK_SPEED_RING_SUBACOUSTIC":  "#cf222e",
    "FK_SPEED_RING_COLD":         "#9a6700",
    "FK_SPEED_RING_AMBIENT":      "#1a7f37",
    "FK_SPEED_RING_THERMO":       "#57606a",
    "FK_SPEED_RING_RG":           "#0969da",
    "FK_SPEED_RING_LG":           "#1a7f37",
    "FK_SPEED_RING_SG":           "#bc4c00",
    "FK_SPEED_RING_PG":           "#9a6700",
    "FK_SPEED_RING_PN":           "#cf222e",
    "BAZ_SCATTER":                "#bc4c00",
    "BAZ_MARKER":                 "#cf222e",
    "SLOWNESS_SCATTER":           "#0969da",
    "SLOWNESS_REF_LINE":          "#bc4c00",
    "ROSE_GRID_PEN":              "#c6cdd5",
    "ROSE_GRID_PEN_STRONG":       "#57606a",
    "ROSE_CARDINAL_TEXT":         "#57606a",
    "ROSE_FILL_LINE":             "#0969da",
    "ROSE_FILL_BRUSH":            (9, 105, 218, 60),
    "TRACE_VEL_LINE":             "#0969da",
    "VELREF_LINE":                "#8c959f",
    "SEMBLANCE_LINE":             "#1a7f37",
    "POL_ENVELOPE":               "#1f2328",
    "POL_RADIAL":                 "#8250df",
    "POL_RECTILINEARITY":         "#0969da",
    "POL_PLANARITY":              "#1a7f37",
    "POL_INCIDENCE":              "#bc4c00",
    "HODOGRAM_TRACE":             (9, 105, 218, 200),
    "HODOGRAM_AXIS":              (154, 103, 0, 220),
    "HODOGRAM_3D_GRID":           (180, 190, 200, 120),
    "PSD_CURVE":                  "#0969da",
    "PSD_CURVE_LOCKED_NEW":       "#cf222e",
    "PSD_MICROBAROM_MARKER":      "#8250df",
    "NOISE_MODEL_PETERSON":       "#666666",
    "NOISE_MODEL_BOWMAN_LO":      "#cf222e",
    "NOISE_MODEL_BOWMAN_HI":      "#bc4c00",
    "RESP_AMP_CURVE":             "#0969da",
    "RESP_PHASE_CURVE":           "#1a7f37",

    # ── Colormap names (mode-independent) ─────────────────────────────────
    "SGRAM_COLORMAP":             "viridis",
    "FK_HEATMAP_COLORMAP":        "turbo",
}

# ═════════════════════════════════════════════════════════════════════════════
# Trace palettes.  DARK is verbatim constants.COLORMAPS; LIGHT darkened for
# pure-white canvas.  Default light positions 7/8 are teal/slate (the naive
# GitHub-light mapping produced near-duplicate blue/green — see audit).
# ═════════════════════════════════════════════════════════════════════════════

COLORMAPS_DARK = {
    "Default":  ["#79c0ff", "#56d364", "#ffa657", "#ff7b72",
                 "#d2a8ff", "#e3b341", "#58a6ff", "#3fb950"],
    "White":    ["#ffffff"],
    "Cyan":     ["#3fd2dd"],   # brightened teal-cyan (light-mode hue, dark-bg lift)
    "Green":    ["#1a6b1a", "#228b22", "#2ca42c", "#3abf3a",
                 "#4ecf4e", "#68dc68", "#88e888", "#aaf0aa"],
    "Blue":     ["#1a4a7a", "#1e5f9e", "#2476bb", "#2e8fd0",
                 "#3daae0", "#55bfec", "#7ad2f5", "#a8e2fb"],
    "Gray":     ["#ffffff", "#d8d8d8", "#b0b0b0", "#888888",
                 "#6a6a6a", "#555555", "#424242", "#303030"],
    "Warm":     ["#ff7b72", "#ffa657", "#ffcc00", "#ff6644",
                 "#ffaa22", "#ff8855", "#ffdd44", "#ff5533"],
    "Cool":     ["#79c0ff", "#56d364", "#00d4c8", "#4ecdc4",
                 "#45b7d1", "#3fb950", "#00b4d8", "#26a641"],
    "Pastel":   ["#aed6f1", "#a9dfbf", "#f9e79f", "#f1948a",
                 "#d7bde2", "#fad7a0", "#a3e4d7", "#f0b27a"],
}

COLORMAPS_LIGHT = {
    "Default":  ["#0969da", "#1a7f37", "#bc4c00", "#cf222e",
                 "#8250df", "#9a6700", "#1b7c83", "#57606a"],
    "White":    ["#000000"],                       # single-color black on white
    "Cyan":     ["#0b7285"],                       # dark teal — pure cyan unreadable on white
    "Green":    ["#0c4a0c", "#115711", "#156415", "#1a711a",
                 "#1e7d1e", "#238a23", "#279727", "#2ca42c"],
    "Blue":     ["#0a3055", "#0f3e67", "#144b78", "#19598a",
                 "#1f669b", "#2474ad", "#2981be", "#2e8fd0"],
    "Gray":     ["#000000", "#151515", "#292929", "#3e3e3e",
                 "#525252", "#676767", "#7b7b7b", "#909090"],
    "Warm":     ["#b62324", "#bc4c00", "#9a6700", "#c2402a",
                 "#b35900", "#a84632", "#997700", "#cf222e"],
    "Cool":     ["#0969da", "#1a7f37", "#0a8f86", "#14807a",
                 "#1b6f8f", "#116329", "#0b7285", "#1a7431"],
    "Pastel":   ["#4a7fa8", "#4e8f68", "#a08420", "#ad5348",
                 "#7c5f96", "#ab7f3f", "#3f8f7f", "#a86a2f"],
}

# Overlay color that stands out against each waveform palette (pick ticks,
# predicted arrivals, pick-mode cursor).  Must contrast every rotation color.
CONTRAST_OVERLAY_DARK = {
    "Default": "#ffffff", "White": "#ff7b72", "Cyan": "#ff7b72",
    "Green":   "#ff6ec7", "Blue":  "#ffa657", "Gray": "#39c5cf",
    "Warm":    "#39c5cf", "Cool":  "#ff7b72", "Pastel": "#ff2d55",
}
CONTRAST_OVERLAY_LIGHT = {
    "Default": "#bf3989", "White": "#cf222e", "Cyan": "#cf222e",
    "Green":   "#bf3989", "Blue":  "#bc4c00", "Gray": "#0b7285",
    "Warm":    "#0b7285", "Cool":  "#cf222e", "Pastel": "#cf222e",
}

# Array dialog per-element trace palette (array_analysis / fk dialogs).
ARRAY_TRACE_PALETTE_DARK = [
    "#58a6ff", "#7ee787", "#f0883e", "#d2a8ff",
    "#f47067", "#cdd9e5", "#ffd700", "#ff69b4",
]
ARRAY_TRACE_PALETTE_LIGHT = [
    "#0969da", "#1a7f37", "#bc4c00", "#8250df",
    "#cf222e", "#1f2328", "#9a6700", "#bf3989",
]

# Predicted-arrival phase window fills get +15 alpha in light mode
# (dark-tuned alphas wash out on white) — used by predictions.py.
PRED_WINDOW_ALPHA_BOOST_LIGHT = 15

# ═════════════════════════════════════════════════════════════════════════════
# Active-theme state + API
# ═════════════════════════════════════════════════════════════════════════════

_THEMES = {"dark": DARK, "light": LIGHT}
_current = "dark"          # module state; use set_theme() to change


class _ThemeBus(QObject):
    """Qt signal hub — dialogs/widgets connect to re-style on toggle."""
    changed = Signal(str)   # emits new theme name ("dark" / "light")


bus = _ThemeBus()


def name() -> str:
    """Active theme name: 'dark' or 'light'."""
    return _current


def is_dark() -> bool:
    return _current == "dark"


def get(token: str) -> str:
    """Return the active-theme hex string for *token* (raises on unknown)."""
    return _THEMES[_current][token]


def rgba(token: str) -> tuple:
    """Return the active-theme (r, g, b, a) tuple for *token*."""
    v = _THEMES[_current][token]
    if not isinstance(v, tuple):
        raise TypeError(f"token {token!r} is not an rgba token: {v!r}")
    return v


def qcolor(token: str) -> QColor:
    """Return the active-theme value for *token* as a QColor."""
    v = _THEMES[_current][token]
    return QColor(*v) if isinstance(v, tuple) else QColor(v)


def colormaps() -> dict:
    """Active-theme trace palettes dict (name → list of hex)."""
    return COLORMAPS_DARK if is_dark() else COLORMAPS_LIGHT


def colors(palette: str | None = None) -> list:
    """Active-theme color list for *palette* (default: 'Default')."""
    cm = colormaps()
    return cm.get(palette or "Default", cm["Default"])


def contrast_overlay(palette: str) -> str:
    """Overlay color that contrasts the given trace palette, active theme."""
    d = CONTRAST_OVERLAY_DARK if is_dark() else CONTRAST_OVERLAY_LIGHT
    return d.get(palette, d["Default"])


def array_trace_palette() -> list:
    return ARRAY_TRACE_PALETTE_DARK if is_dark() else ARRAY_TRACE_PALETTE_LIGHT


# ── Color math ────────────────────────────────────────────────────────────────

def _hex_to_rgb(c: str) -> tuple:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def mix(c1: str, c2: str, t: float) -> str:
    """Blend hex color *c1* toward *c2* by fraction *t* (0..1); solid hex out."""
    r1 = _hex_to_rgb(c1)
    r2 = _hex_to_rgb(c2)
    return "#%02x%02x%02x" % tuple(
        round(a + (b - a) * t) for a, b in zip(r1, r2))


def fg_for(color: str) -> str:
    """Readable text color for the given background (token name or hex).

    Dark backgrounds get white (matches the pre-refactor `color: white`
    button text verbatim); pale backgrounds (light-mode neutral buttons,
    gold active-mode buttons) get FG_TEXT.
    """
    c = get(color) if color in _THEMES[_current] else color
    r, g, b = _hex_to_rgb(c)
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#ffffff" if lum < 140 else get("FG_TEXT")


def hover(color: str) -> str:
    """Solid hover variant of *color* (a token name or '#rrggbb').

    Replaces the old `{color}cc` QSS alpha trick (alpha 0.8 over the dark
    panel ≈ 20% blend toward BG_PANEL).  Dark: blend toward BG_PANEL —
    reproduces the current look exactly.  Light: subtractive 20% toward
    black, so hover still reads as "pressed-in" instead of washing out.
    """
    c = get(color) if color in _THEMES[_current] else color
    return mix(c, get("BG_PANEL"), 0.20) if is_dark() else mix(c, "#000000", 0.20)


def pressed(color: str) -> str:
    """Solid pressed variant — replaces the old `{color}88` alpha trick
    (alpha 0.53 over the dark panel ≈ 47% blend)."""
    c = get(color) if color in _THEMES[_current] else color
    return mix(c, get("BG_PANEL"), 0.47) if is_dark() else mix(c, "#000000", 0.35)


# ── Qt application palette ────────────────────────────────────────────────────

def qpalette() -> QPalette:
    """QPalette built from the active theme (app.py applies on start/toggle)."""
    btn_text = "#ffffff" if is_dark() else get("FG_TEXT")
    pal = QPalette()
    for role, col in [
        (QPalette.ColorRole.Window,          get("BG_WINDOW")),
        (QPalette.ColorRole.WindowText,      get("FG_TEXT")),
        (QPalette.ColorRole.Base,            get("BG_INPUT")),
        (QPalette.ColorRole.AlternateBase,   get("BG_PANEL")),
        (QPalette.ColorRole.Text,            get("FG_TEXT")),
        (QPalette.ColorRole.Button,          get("BG_INPUT")),
        (QPalette.ColorRole.ButtonText,      btn_text),
        (QPalette.ColorRole.Highlight,       get("ACCENT")),
        (QPalette.ColorRole.HighlightedText, "#ffffff"),
    ]:
        pal.setColor(role, QColor(col))
    return pal


# ── Persistence (~/.config/gwv/settings.json) ─────────────────────────────────

def _load_settings() -> dict:
    if os.path.exists(_SETTINGS_FILE):
        try:
            with open(_SETTINGS_FILE) as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_settings(updates: dict):
    d = _load_settings()
    d.update(updates)
    os.makedirs(os.path.dirname(_SETTINGS_FILE), exist_ok=True)
    with open(_SETTINGS_FILE, "w") as f:
        json.dump(d, f, indent=2)


def load_saved_theme() -> str:
    """Set the active theme from settings.json (call before first paint)."""
    global _current
    saved = _load_settings().get("theme", "dark")
    _current = saved if saved in _THEMES else "dark"
    return _current


def set_theme(theme_name: str, save: bool = True):
    """Switch the active theme, persist it, and emit bus.changed."""
    global _current
    if theme_name not in _THEMES:
        raise ValueError(f"unknown theme {theme_name!r}")
    if theme_name == _current:
        return
    _current = theme_name
    if save:
        _save_settings({"theme": theme_name})
    bus.changed.emit(theme_name)
