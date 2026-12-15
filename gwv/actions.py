# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
actions.py — emit-on-mutate setters for shared domain state.

Every mutation of cross-component domain state (event origin, filter band)
goes through one of these functions, which mutate gwv.state and then
emit the matching bus signal.  Components that display the data subscribe
to the signal; nothing patches another component's widgets directly.

Rule: if you set state["event_*"] or state["freqmin"/"freqmax"] anywhere
else, you have created a silent mutation that the rest of the app cannot
see.  Add a setter here instead.
"""
from . import state as _st
from .signals import _sigs_ref


def _time_float(t):
    """event_time is always stored as epoch float (or None)."""
    return None if t is None else float(t)


_KEEP = object()   # set_event_quiet sentinel: leave this field unchanged


def set_event_quiet(lat=_KEEP, lon=_KEEP, time=_KEEP, label=_KEEP,
                    depth=_KEEP, orid=_KEEP):
    """Update active-event fields WITHOUT emitting origin_changed.

    For callers that sequence their own refresh (event-bar switching,
    project restore, AutoPick's per-origin loop, clear_data).  Only the
    fields passed are changed; depth None → 0.0; time stored as float.
    """
    if lat is not _KEEP:
        _st.state["event_lat"] = lat
    if lon is not _KEEP:
        _st.state["event_lon"] = lon
    if time is not _KEEP:
        _st.state["event_time"] = _time_float(time)
    if label is not _KEEP:
        _st.state["event_label"] = label
    if depth is not _KEEP:
        _st.state["event_depth"] = depth if depth is not None else 0.0
    if orid is not _KEEP:
        _st.state["orid"] = orid


def set_event(lat, lon, time, label="", depth=0.0, orid=None):
    """Set the active event origin (any field may be None) → origin_changed."""
    _st.state["event_lat"]   = lat
    _st.state["event_lon"]   = lon
    _st.state["event_time"]  = _time_float(time)
    _st.state["event_label"] = label
    _st.state["event_depth"] = depth if depth is not None else 0.0
    _st.state["orid"]        = orid
    s = _sigs_ref()
    if s:
        s.origin_changed.emit()


def clear_event():
    """Clear the active event origin → origin_changed.

    If an orid is active and a DB is open, deletes the origin's assoc
    and origerr rows (and the origin/event rows themselves).
    """
    orid = _st.state.get("orid")
    db = _st._db[0]
    if orid is not None and db is not None:
        try:
            db.delete_associations(orid)
        except Exception as e:
            print(f"  clear_event assoc: {e}")
        try:
            db.delete_origerr(orid)
        except Exception as e:
            print(f"  clear_event origerr: {e}")
        try:
            db.delete_magnitudes_for_orid(orid)
        except Exception as e:
            print(f"  clear_event netmag/stamag: {e}")
        try:
            db.delete_origin(orid)
        except Exception as e:
            print(f"  clear_event origin: {e}")
    set_event(None, None, None, "", 0.0, orid=None)


def set_filter(fmin, fmax):
    """Set the bandpass corners (0, 0 = no filter) → filter_changed."""
    _st.state["freqmin"] = fmin
    _st.state["freqmax"] = fmax
    s = _sigs_ref()
    if s:
        s.filter_changed.emit()
