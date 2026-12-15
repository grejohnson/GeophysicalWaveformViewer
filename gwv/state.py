# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
state.py — All runtime-mutable shared state.

Every module reads/writes these objects in place (dict keys, list[0] cells).
No Qt objects live here — this module is importable before QApplication exists.
"""
from .constants import TRACE_SCALE, PICK_UNDO_MAX

# ── Primary data state ─────────────────────────────────────────────────────────
state = {
    "unique_traces":  [],
    "hidden_traces":  [],   # 'x' with a project open: out of view and out of
                            # every tool, but still saved in the project
    "cache":         {},   # (sta, fmin, fmax, rm_resp, out, infra_sens) → (t, d, t_dec, d_dec)
    "freqmin":        0.0,
    "freqmax":        0.0,
    "filter_poles":   4,
    "filter_causal":  False,
    "n_show":         9999,
    "canvas":         None,   # pg.PlotWidget — set by build_figure()
    "lines":          {},     # sta → PlotDataItem
    "offsets":        {},     # sta → float y-offset
    "pens":           {},     # sta → color str
    "labels":         {},     # kept for compat
    "arrivals":       {},     # sta → PlotDataItem
    "separators":     [],     # list of pg.InfiniteLine
    "amp_scale_items":{},     # sta → [bar, lbl0..lblN, unit_lbl]
    "scroll_pos":     0,
    "xlim_global":    None,
    "processing":     False,
    "load_mode":      "fresh",    # 'fresh' | 'append' | 'restore'
    "selected_traces": set(),     # station names currently selected on canvas
    "event_lat":      None,
    "event_lon":      None,
    "event_time":     None,
    "event_label":    "",
    "event_depth":    0.0,    # source depth, km (used by TauP predicted arrivals)
    "orid":           None,   # active origin ID in DB (None = no DB origin)
    "auto_associate": False,  # 'a' toggle: new picks auto-associate to active orid
    "velocity":       340.0,
    "remove_response":        False,   # True if any station has response removal active
    "resp_stas":              set(),   # explicit set of station codes with resp removal ON
    "resp_output":            "VEL",
    "infra_sensitivity_only": True,   # D-instrument channels: ncalib only by default
}

# ── Slot identity ─────────────────────────────────────────────────────────────
_next_slot_id = [1]              # monotonically increasing counter

# ── Per-slot filter overrides ──────────────────────────────────────────────────
_slot_filter = {}                # {slot_id: (fmin, fmax)} — overrides global filter

# ── Amplitude scale ────────────────────────────────────────────────────────────
_trace_scale  = [TRACE_SCALE]   # global multiplier (A+ / A-)
_trace_scales = {}               # per-slot multiplier (wheel scroll)
_manual_scales = {}              # per-slot user tweaks (wheel / box amp zoom) —
                                 # survive provisional rescales; cleared by
                                 # explicit Normalize / Relative Amp
_trace_peaks = {}                # {slot_id: (cache_key, peak)} — memoized display
                                 # peaks that survive cache eviction, so a
                                 # per-slot filter on N traces reprocesses only
                                 # those N, not the whole dataset. A memo is
                                 # valid only while its stored cache_key matches
                                 # _mk_cache_key(sid) under current settings.

# ── UI widget refs (set by app.py after widget creation) ──────────────────────
# Using [None] containers avoids `global` statements in every module.
main_window     = [None]    # QMainWindow
_vscroll        = [None]    # QScrollBar (vertical — lane scroll)
_hscroll        = [None]    # QScrollBar (horizontal — time pan)
_left_ax        = [None]    # _MultiLineLeftAxis
_sgram_panel    = [None]    # _DetachablePanel
_sgram_pw       = [None]    # pg.PlotWidget inside spectrogram panel
_sgram_image    = [None]    # pg.ImageItem in spectrogram
_sgram_title    = [None]    # pg.LabelItem title
_preset_combo   = [None]    # QComboBox for filter presets
_lanes_combo    = [None]    # QComboBox for visible lanes
n_show_entry    = [None]    # QLineEdit showing visible lane count
_event_bar      = [None]    # widgets.event_bar.EventBar instance

# ── Scrollbar guard ────────────────────────────────────────────────────────────
_sb_guard = [False]
_hsb_guard = [False]   # horizontal (time) scrollbar re-entry guard

# ── Pending x-range change (debounced) ────────────────────────────────────────
_pending_xlim = [None]

# ── Pending y-range change (debounced; box-zoom lane snap) ────────────────────
_pending_ylim = [None]

# ── Zoom / rubber-band mode ────────────────────────────────────────────────────
_in_rect_mode = [False]
_zoom_btn     = [None]    # QPushButton ref for the Box Zoom button
_view_history = []        # (x0,x1,y0,y1) stack for right-click undo

# ── Trace selection anchor (for Shift+click range selection) ──────────────────
_sel_anchor = [None]    # slot_id of the anchor trace, or None

# ── Visible lanes (shadows constants.VISIBLE_LANES; mutated by lane-count combo) ──
VISIBLE_LANES = 20

# ── Spectrogram state ──────────────────────────────────────────────────────────
_sgram_region  = [None]      # pg.LinearRegionItem on main plot
_sgram_sta     = [None]      # station name currently shown
_sgram_cmname  = ['viridis']
_sgram_clim    = ['auto']
_sgram_nperseg = [256]
_sgram_winfunc = ['hann']
_sgram_ylim    = [None]      # (fmin, fmax) Hz display limits, or None = full band

# ── Cursor / interaction state ─────────────────────────────────────────────────
_ref_line         = [None]   # pg.InfiniteLine  ('l' key)
_dual_region      = [None]   # pg.LinearRegionItem ('d' key)
_fk_time_updaters = []       # [(t0_entry, t1_entry), ...] from open FK dialogs
_crosshair_vline  = [None]
_crosshair_hline  = [None]
_crosshair_label  = [None]
_crosshair_proxy  = [None]
_crosshair_active = [False]

# ── Instrument response ────────────────────────────────────────────────────────
_inventory      = [None]  # obspy.Inventory or None
_resp_peaks     = {}      # slot_id → 99th-pct physical amplitude after remove_response
                          # (Pa, m/s, …).  Used by info ruler to show physical units.
_raw_trace_data = {}      # slot_id → raw numpy array (guaranteed pre-processing counts).
                          # Written on first load and after every disk refresh so
                          # process_trace always deconvolves from un-touched raw data.

# ── Map widget refs ────────────────────────────────────────────────────────────
_map_dlg_ref         = [None]
_map_panel_ref       = [None]   # legacy compat
_map_pw_ref          = [None]   # pg.PlotWidget (2-D map)
_map_inset_ref       = [None]   # pg.ViewBox — bottom-left relocation inset
_map_sta_scat        = [None]   # pg.ScatterPlotItem stations
_map_evt_scat        = [None]   # pg.ScatterPlotItem event
_map_text_items      = []
_map_3d_view         = [None]   # GLViewWidget
_map_3d_items        = []       # GLItems: station/event markers
_map_3d_globe_built  = [False]
_map_coast_segs      = [None]   # None=not started, []=loading, [...]=ready
_map_coast_items     = []       # PlotDataItems (coastline outlines)
_map_border_segs     = [None]   # None=not started, {}=loading, {'countries':…,'states':…}=ready
_map_border_items    = []       # PlotDataItems (country/state boundary lines)
_map_land_item       = [None]   # _LandFillItem
_map_tiers           = {}       # '50m'/'10m' → 'loading' | {layer: [(xs, ys, bbox)]}
_map_tier_items      = []       # items drawn from a finer tier (view-cropped)
_map_tier_state      = [None]   # (picks, bbox) last drawn — skip redundant redraws
_map_layer_imgs      = {}       # name → numpy (H,W,3) uint8
_map_active_layer    = ['Standard']
_map_marble_item     = [None]   # pg.ImageItem background
_map_3d_base_items   = []       # GLItems: ocean/land/coast (rebuilt on layer change)
_map_sol_table       = [None]   # QTableWidget ref (solutions selector)

# ── File-path map for head-only SAC loads ─────────────────────────────────────
_sac_file_map = {}         # station → file path (consumed by ensure_cached)
_loaded_source_files = []  # original files the user loaded (persists for project save)

# ── Open FK windows (keeps QDialog Python ref alive) ──────────────────────────
_fk_windows = []

# ── Open Array Analysis windows ──────────────────────────────────────────────
_array_analysis_windows = []

# ── Dialog instance counters ──────────────────────────────────────────────────
_psd_dlg_counter      = [0]
_fk_trend_dlg_counter = [0]

# ── Per-trace scale ────────────────────────────────────────────────────────────
# (duplicate ref for modules that only import state, not trace_scale directly)
def get_trace_scale():
    return _trace_scale[0]


# ── Project / database state ───────────────────────────────────────────────────
_project    = [None]   # analysis.project.Project instance or None
_db         = [None]   # analysis.db.GWVDatabase instance or None

# ── Pick state ────────────────────────────────────────────────────────────────
# All picks are DB-backed arrivals (DB is always present — in-memory temp or
# file-backed project).  Each entry mirrors CSS arrival fields plus GUI refs.
_db_picks = []

# Pick undo stack — list of dicts describing reversible actions.
# Each entry: {'action': 'add'|'delete', 'pick': <pick dict (no GUI refs)>}
# Capped at PICK_UNDO_MAX entries; oldest falls off the bottom.
_pick_undo_stack = []

# Pick mode active flag
_pick_mode_active = [False]

# Pick mode button ref (for style toggle)
_pick_btn = [None]

# SignalProxy for canvas click events in pick mode
_pick_click_proxy = [None]

# Pick-mode cursor: vertical line + time readout following the mouse
_pick_cursor_vline = [None]
_pick_cursor_label = [None]
_pick_move_proxy   = [None]

# Custom phases added during this session: {'seismic': [...], 'infrasound': [...]}
_custom_phases = {'seismic': [], 'infrasound': []}


def has_min_metadata() -> bool:
    """
    Return True if at least one station has coordinates + channel in the DB.
    This is the gate for: FK Accept, wfdisc export, and any other capability
    that requires authoritative metadata.

    Minimum threshold: site table has ≥1 row with non-null sta/lat/lon,
                       sitechan table has ≥1 corresponding row.
    """
    db = _db[0]
    if db is None:
        return False
    try:
        return db.has_min_metadata()
    except Exception:
        return False


def push_undo(action: str, pick: dict):
    """Push a reversible pick action onto the undo stack (capped at PICK_UNDO_MAX)."""
    entry = {'action': action, 'pick': {k: v for k, v in pick.items()
                                         if k not in ('item', 'label')}}
    _pick_undo_stack.append(entry)
    if len(_pick_undo_stack) > PICK_UNDO_MAX:
        _pick_undo_stack.pop(0)


def pop_undo() -> dict | None:
    """Pop the most recent undo entry, or None if stack is empty."""
    if _pick_undo_stack:
        return _pick_undo_stack.pop()
    return None
