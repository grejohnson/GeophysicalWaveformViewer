# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
plot/spectrogram.py — Spectrogram panel toggle, region callback, and rendering.
"""
from gwv.constants import dbg as _dbg
import numpy as np
from PySide6.QtCore import QRectF
import pyqtgraph as pg
from scipy.signal import spectrogram as _scipy_spectrogram

from .. import state as _st
from ..dsp import _mk_cache_key


# True when toggle_sgram created the dual cursor itself (panel close then
# removes it again); False when the user already had one up ('d').
_auto_dual = [False]


def toggle_sgram():
    """Show/hide the spectrogram panel.

    The panel has no private region cursor — it borrows GWV's dual-line
    cursor ('d') as its time window.  Opening the panel creates the dual
    cursor if it isn't up; moving it re-renders the spectrogram
    (debounced).  Removing the dual cursor ('d') closes the panel."""
    pw = _st.state.get("canvas")
    if not pw:
        return
    if _st._sgram_region[0] is None:
        from .cursors import toggle_dual_cursor
        if _st._dual_region[0] is None:
            toggle_dual_cursor()
            _auto_dual[0] = True
        else:
            _auto_dual[0] = False
        region = _st._dual_region[0]
        if region is None:
            return
        region.sigRegionChanged.connect(_on_sgram_region_changed)
        _st._sgram_region[0] = region   # alias — shared with cursors.py
        # Default to first visible trace
        traces = _st.state["unique_traces"][:_st.state["n_show"]]
        if traces and _st._sgram_sta[0] is None:
            from ..dsp import slot_id
            _st._sgram_sta[0] = slot_id(traces[0])
        _st._sgram_panel[0].setVisible(True)
        _update_spectrogram()
    else:
        try:
            _st._sgram_region[0].sigRegionChanged.disconnect(
                _on_sgram_region_changed)
        except (TypeError, RuntimeError):
            pass
        _st._sgram_region[0] = None
        _st._sgram_panel[0].setVisible(False)
        if _auto_dual[0] and _st._dual_region[0] is not None:
            from .cursors import toggle_dual_cursor
            toggle_dual_cursor()   # panel created it — take it down again
        _auto_dual[0] = False


# Signature of the last successfully rendered image.  The cache key embeds
# the filter/response settings, so a filter change (which rebuilds the cache
# under a NEW key) makes the signature differ and refresh_if_stale() below
# recomputes.  Previously nothing re-triggered _update_spectrogram after a
# filter apply, so the panel silently kept the stale (raw-data) image.
_last_sig = [None]


def _current_sig():
    """Signature of what the panel *should* be showing right now, or None."""
    if (_st._sgram_region[0] is None or _st._sgram_sta[0] is None
            or _st._sgram_panel[0] is None
            or not _st._sgram_panel[0].isVisible()):
        return None
    t0, t1 = _st._sgram_region[0].getRegion()
    return (_mk_cache_key(_st._sgram_sta[0]),
            round(t0, 3), round(t1, 3),
            _st._sgram_nperseg[0], _st._sgram_winfunc[0],
            _st._sgram_clim[0], _st._sgram_cmname[0])


def refresh_if_stale():
    """Recompute the spectrogram only if its inputs have changed.

    Called from refresh_traces() so filter applies, response removal, and
    progressive cache fills all propagate to the panel.  Cheap when nothing
    changed (a tuple compare).
    """
    sig = _current_sig()
    if sig is None or sig == _last_sig[0]:
        return
    _update_spectrogram()


def _update_spectrogram():
    """Compute spectrogram for the active station in the current region."""
    if _st._sgram_region[0] is None or _st._sgram_sta[0] is None:
        return
    sid = _st._sgram_sta[0]
    cache_k = _mk_cache_key(sid)
    if cache_k not in _st.state["cache"]:
        return
    t0, t1 = _st._sgram_region[0].getRegion()
    if t1 - t0 < 0.5:
        return

    t_all, d_all = _st.state["cache"][cache_k][0], _st.state["cache"][cache_k][1]
    mask  = (t_all >= t0) & (t_all <= t1)
    t_sel = t_all[mask]
    d_sel = d_all[mask].astype(np.float64)
    if len(d_sel) < 32:
        return

    dt = float(np.median(np.diff(t_sel)))
    if dt <= 0:
        return
    fs       = 1.0 / dt
    nperseg  = min(_st._sgram_nperseg[0], max(8, len(d_sel) // 4))
    noverlap = nperseg * 3 // 4

    freqs, t_sg, Sxx = _scipy_spectrogram(d_sel, fs=fs,
                                           nperseg=nperseg, noverlap=noverlap,
                                           window=_st._sgram_winfunc[0])
    Sxx_db = 10.0 * np.log10(Sxx + 1e-20)

    # Colour range based on selected scale preset
    if _st._sgram_clim[0] == 'wide':
        vmin = float(np.percentile(Sxx_db, 1))
        vmax = float(np.percentile(Sxx_db, 99.9))
    elif _st._sgram_clim[0] == 'narrow':
        vmin = float(np.percentile(Sxx_db, 20))
        vmax = float(np.percentile(Sxx_db, 95))
    else:   # 'auto'
        vmin = float(np.percentile(Sxx_db, 5))
        vmax = float(np.percentile(Sxx_db, 99))

    # Apply active colormap
    try:
        _st._sgram_image[0].setColorMap(pg.colormap.get(_st._sgram_cmname[0]))
    except Exception as e:
        _dbg(1, f"plot.spectrogram._update_spectrogram swallowed: {e}")

    # ImageItem expects shape (n_time_bins, n_freq_bins)
    img = Sxx_db.T
    _st._sgram_image[0].setImage(img, levels=(vmin, vmax), autoLevels=False)

    # Position image in absolute UTC-timestamp / Hz space
    dt_sg = (t_sg[1] - t_sg[0]) if len(t_sg) > 1 else (t1 - t0)
    df    = (freqs[1] - freqs[0]) if len(freqs) > 1 else 1.0
    _st._sgram_image[0].setRect(QRectF(
        t0 + t_sg[0],           # x origin  (absolute UTC timestamp)
        freqs[0],               # y origin  (Hz)
        t_sg[-1] - t_sg[0] + dt_sg,  # width  (seconds)
        freqs[-1] - freqs[0] + df,   # height (Hz)
    ))

    # Synchronise x-range of spectrogram to the region bounds
    _st._sgram_pw[0].setXRange(t0, t1, padding=0.02)
    # Y-range: user limits from the header spinners, clamped to the data
    # band; None = full band
    ylim = _st._sgram_ylim[0]
    if ylim:
        y0 = max(float(ylim[0]), freqs[0])
        y1 = min(float(ylim[1]), freqs[-1])
        if y1 <= y0:
            y0, y1 = freqs[0], freqs[-1]
        _st._sgram_pw[0].setYRange(y0, y1, padding=0)
    else:
        _st._sgram_pw[0].setYRange(freqs[0], freqs[-1], padding=0.02)

    # _sgram_sta holds a slot_id, not a station name — match by slot_id
    # (referencing an undefined `sta` here used to NameError on every update,
    # so the title never showed the station).
    from ..dsp import slot_id as _slot_id
    net_sta = ""
    traces  = _st.state["unique_traces"][:_st.state["n_show"]]
    for tr in traces:
        if _slot_id(tr) == sid:
            net_sta = f"{tr.stats.network}.{tr.stats.station}"
            break
    # Record what was just rendered so refresh_if_stale() can skip no-ops
    _last_sig[0] = _current_sig()

    dur = t1 - t0
    _st._sgram_title[0].setText(
        f"Spectrogram  ·  {net_sta or f'slot {sid}'}  ·  {dur:.1f} s window  ·  "
        f"click a trace lane to change station"
    )


# Debounce timer — created lazily on first use so module is importable before
# QApplication exists.  The timer is a module-level singleton.
from PySide6.QtCore import QTimer as _QTimer

_sgram_timer = None


def _get_sgram_timer():
    global _sgram_timer
    if _sgram_timer is None:
        _sgram_timer = _QTimer()
        _sgram_timer.setSingleShot(True)
        _sgram_timer.timeout.connect(_update_spectrogram)
    return _sgram_timer


# Debounce: update 150 ms after the last drag event (lazy timer)
def _on_sgram_region_changed():
    _get_sgram_timer().start(150)
