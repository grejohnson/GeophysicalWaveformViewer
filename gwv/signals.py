# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
signals.py — Cross-thread Qt signal bus.

_sigs is None until app.py calls init_signals() after QApplication is created.
Every background thread emits on _sigs; every GUI slot connects to it.
No module other than app.py should call init_signals().
"""
from PySide6.QtCore import QObject, Signal

# Populated once by app.py after QApplication exists
_sigs: "Signals | None" = None   # noqa: F821


class Signals(QObject):
    # ── Infrastructure ────────────────────────────────────────────────────────
    status     = Signal(str)     # any text → status bar (thread-safe)
    refresh    = Signal()        # trigger refresh_traces() on GUI thread
    loaded     = Signal(object)  # unique trace list → _finish_load
    err        = Signal(str)     # error text → status bar
    coast      = Signal()        # coastline ready → _draw_coastline
    marble     = Signal()        # map layer image ready → _apply_marble_background
    inv_loaded = Signal(object)  # ObsPy Inventory → set _inventory
    fk_done    = Signal(object)  # FK result dict/None → FK dialog callback
    psd_done   = Signal(object)  # PSD result dict → PSD/FK-trend callback
    predicts_done = Signal(object)  # predicted-arrival payload → predictions._on_predicts_done

    # ── Domain signals — single source of truth notifications ─────────────────
    #
    # Any component that *changes* domain data emits the relevant signal.
    # Any component that *displays or depends on* that data connects a slot.
    # No component holds a private copy — it reacts to the signal instead.
    #
    # load_mode carried by traces_changed:
    #   'fresh'   — new data loaded from scratch; reset filter/response
    #   'append'  — data appended to existing session; preserve filter/response
    #   'restore' — project reopened; restore saved filter/response from project

    traces_changed   = Signal(str)    # load_mode → canvas, FK, PSD, corr, TauP, mag
    filter_changed   = Signal()       # freqmin/freqmax/normalize changed → canvas, dialogs
    origin_changed   = Signal()       # event lat/lon/time/depth → canvas, map, TauP, locator, mag
    wfdisc_changed   = Signal()       # wfdisc rows added/deleted → metadata dialog, canvas
    arrivals_changed = Signal()       # picks added/deleted/edited → canvas, mag
    amplitudes_changed = Signal()     # amplitude rows added/updated/deleted → mag dialog
    selection_changed = Signal(object) # set of selected station names → canvas, tools
    location_done    = Signal(object) # LocationResult → location dialog callback


def _sigs_ref():
    """Return the current _sigs instance (callable so late imports always get the live object)."""
    return _sigs


def connect_until_closed(dlg, signal, slot):
    """Connect slot to a bus signal, auto-disconnecting when dlg closes.

    Every dialog that subscribes to the global bus MUST use this (or an
    equivalent explicit disconnect) — otherwise reopening the dialog
    accumulates stale slots that all fire on the next emit.
    """
    signal.connect(slot)

    def _disconnect(*_):
        try:
            signal.disconnect(slot)
        except (TypeError, RuntimeError):
            pass  # already disconnected / signals object gone

    dlg.finished.connect(_disconnect)
    return slot


def init_signals() -> Signals:
    """Create the Signals instance and store it as the module-level _sigs.
    Must be called after QApplication(sys.argv)."""
    global _sigs
    _sigs = Signals()
    return _sigs
