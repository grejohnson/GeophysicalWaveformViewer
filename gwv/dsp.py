# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dsp.py — Pure signal processing and geodetic helpers.

No Qt imports.  Safe to use in background threads and unit tests.
All functions read from state.state and state._inventory but never mutate them
(except process_trace, which mutates nothing — it works on copies).
"""
from gwv.constants import dbg as _dbg
import numpy as np
from .datasources.fdsn_client import make_fdsn_client
from obspy.geodetics.base import gps2dist_azimuth

from .state import state, _inventory, _resp_peaks, _raw_trace_data
from .constants import MAX_PTS
from . import constants as _c
from .signals import _sigs_ref


# ── Slot identity ─────────────────────────────────────────────────────────────

def slot_id(tr) -> int:
    """Return the trace's unique slot identifier (int).

    Falls back to id(tr) if the trace hasn't been through
    build_unique_traces() yet — this should never be relied on
    but prevents KeyError in edge cases.
    """
    return getattr(tr, '_slot_id', id(tr))


def slots_for_station(sta: str) -> list[int]:
    """Return all slot_ids in unique_traces matching a real station name."""
    return [slot_id(tr) for tr in state.get("unique_traces", [])
            if tr.stats.station == sta]


# ── Cache key ──────────────────────────────────────────────────────────────────
def _mk_cache_key(tr_or_sid):
    """Build the per-trace cache key from current processing settings.

    Accepts a Trace object or an integer slot_id.  When given a Trace,
    uses slot_id(tr) for the key and tr.stats.station for resp_stas
    membership.  When given an int (from an existing cache key), looks
    up the station name from unique_traces.

    k[0] = slot_id (int)
    k[3] = whether THIS station has response removal active
    """
    if isinstance(tr_or_sid, int):
        sid = tr_or_sid
        # Resolve real station name for resp_stas check
        _sta = None
        for _tr in state.get("unique_traces", []):
            if getattr(_tr, '_slot_id', None) == sid:
                _sta = _tr.stats.station
                break
        if _sta is None:
            _sta = ''
    else:
        sid = slot_id(tr_or_sid)
        _sta = tr_or_sid.stats.station

    _resp_stas = state.get("resp_stas")
    _sta_resp = (
        state.get("remove_response", False)
        and (_resp_stas is None or _sta in _resp_stas)
    )
    # Per-slot filter override; fall back to global
    from . import state as _st_mod
    _filt = _st_mod._slot_filter.get(sid)
    _fmin = _filt[0] if _filt else state["freqmin"]
    _fmax = _filt[1] if _filt else state["freqmax"]
    return (
        sid,
        _fmin, _fmax,
        _sta_resp,
        state.get("resp_output", "VEL"),
        state.get("infra_sensitivity_only", True),
        state.get("filter_poles", 4),
        state.get("filter_causal", False),
    )


# ── Geodetics ──────────────────────────────────────────────────────────────────
def get_distance(tr):
    if state["event_lat"] is None or state["event_lon"] is None:
        return 99999
    try:
        dist, _, _ = gps2dist_azimuth(
            state["event_lat"], state["event_lon"],
            tr.stats.sac["stla"], tr.stats.sac["stlo"],
        )
        return dist / 1000
    except Exception:
        return 99999


def get_dist_baz(tr):
    """Returns (dist_km, back_azimuth_deg) or (99999, None) when unavailable."""
    if state["event_lat"] is None or state["event_lon"] is None:
        return 99999, None
    try:
        dist, _, baz = gps2dist_azimuth(
            state["event_lat"], state["event_lon"],
            tr.stats.sac["stla"], tr.stats.sac["stlo"],
        )
        return dist / 1000, baz
    except Exception:
        return 99999, None


STITCH_MAX_GAP = 3   # samples: a gap this small is filled (linear) and joined


def stitch_segments(stream, max_gap=STITCH_MAX_GAP):
    """Join a channel's consecutive segments into one trace when they are
    really one recording split by the server (EarthScope cuts at 00:00
    UTC, MiniSEED records overlap a few seconds):

      - overlap  → joined only if the overlapping samples are IDENTICAL
                   (the same records sent twice); the duplicate is dropped
      - gap of 1…max_gap missing samples → filled by linear interpolation
      - anything else — a larger gap, segments off each other's sample
        grid (> 0.1 sample), different rates, or an overlap whose samples
        DISAGREE — stays separate, so real gaps and conflicts are never
        hidden

    Returns (new list of traces, notes [str]).  Traces are new objects
    only where joined; others pass through unchanged."""
    import numpy as _np
    by_id, order = {}, []
    for tr in stream:
        k = (tr.id, round(float(tr.stats.sampling_rate), 6))
        if k not in by_id:
            by_id[k] = []
            order.append(k)
        by_id[k].append(tr)
    out, notes = [], []
    for k in order:
        trs = sorted(by_id[k], key=lambda t: float(t.stats.starttime))
        cur = trs[0]
        for nxt in trs[1:]:
            sr = float(cur.stats.sampling_rate)
            off = (float(nxt.stats.starttime) - float(cur.stats.starttime)) * sr
            n_off = int(round(off))
            why = None
            if abs(off - n_off) > 0.1:
                why = f"off the sample grid by {abs(off - n_off):.2f} sample"
            else:
                a, b = cur.data, nxt.data
                if n_off <= len(a):                      # overlap / abutting
                    ov = min(len(a) - n_off, len(b))
                    if not _np.array_equal(a[n_off:n_off + ov], b[:ov]):
                        why = f"{ov}-sample overlap with DIFFERENT samples"
                    else:
                        data = _np.concatenate([a, b[ov:]]) if ov < len(b) else a
                        if ov:
                            notes.append(f"{cur.id}: {ov}-sample duplicate "
                                         f"overlap removed at {nxt.stats.starttime}")
                else:
                    miss = n_off - len(a)
                    if miss > max_gap:
                        why = f"{miss}-sample gap (> {max_gap})"
                    else:
                        fill = _np.linspace(float(a[-1]), float(b[0]),
                                            miss + 2)[1:-1].astype(a.dtype)
                        data = _np.concatenate([a, fill, b])
                        notes.append(f"{cur.id}: {miss}-sample gap filled "
                                     f"(linear) at {cur.stats.endtime}")
            if why is not None:
                notes.append(f"{cur.id}: NOT joined at {nxt.stats.starttime} — {why}")
                out.append(cur)
                cur = nxt
                continue
            joined = cur.copy()
            joined.data = _np.ascontiguousarray(data)    # npts follows data
            cur = joined
        out.append(cur)
    return out, notes


def build_unique_traces(stream):
    """Sort all traces and assign a unique integer _slot_id to each.

    No deduplication — every trace gets its own slot, even if the same
    station appears multiple times (different days, duplicate loads).
    Sort order: (distance, station, starttime) when an origin is set,
    else (station, starttime).
    """
    from . import state as _st_mod   # avoid circular at module level

    if state["event_lat"] is not None:
        has_coords = [tr for tr in stream if get_distance(tr) < 99999]
        no_coords  = [tr for tr in stream if get_distance(tr) >= 99999]
        sorted_tr = (
            sorted(has_coords,
                   key=lambda tr: (get_distance(tr), tr.stats.station,
                                   float(tr.stats.starttime)))
            + sorted(no_coords,
                     key=lambda tr: (tr.stats.station,
                                     float(tr.stats.starttime)))
        )
    else:
        sorted_tr = sorted(list(stream),
                           key=lambda tr: (tr.stats.station,
                                           float(tr.stats.starttime)))

    # Assign monotonically increasing slot_ids
    counter = _st_mod._next_slot_id[0]
    for tr in sorted_tr:
        if not hasattr(tr, '_slot_id'):
            tr._slot_id = counter
            counter += 1
    _st_mod._next_slot_id[0] = counter

    return sorted_tr


def fetch_missing_coords(stream, status_fn=None):
    """
    Called from the background load thread.
    status_fn — thread-safe callable for progress text (e.g. _sigs.status.emit).
    """
    _report = status_fn if callable(status_fn) else (lambda s: None)
    missing = [tr for tr in stream
               if not hasattr(tr.stats, "sac") or "stla" not in tr.stats.sac]
    if not missing:
        return
    _report(f"Fetching coords for {len(missing)} traces from IRIS…")
    try:
        client = make_fdsn_client("EARTHSCOPE", timeout=10)
        t      = stream[0].stats.starttime
        kwargs = dict(network="*", station="*", channel="*",
                      starttime=t, endtime=t + 7200, level="channel")
        if state["event_lat"] is not None:
            kwargs["latitude"]  = state["event_lat"]
            kwargs["longitude"] = state["event_lon"]
            kwargs["maxradius"] = 20.0
        inv = client.get_stations(**kwargs)
        for tr in missing:
            try:
                coords = inv.get_coordinates(tr.id, tr.stats.starttime)
                if not hasattr(tr.stats, "sac"):
                    tr.stats.sac = {}
                tr.stats.sac["stla"] = coords["latitude"]
                tr.stats.sac["stlo"] = coords["longitude"]
            except Exception as e:
                print(f"  No coords for {tr.id}: {e}")
    except Exception as e:
        print(f"  IRIS fetch skipped: {e}")


# ── Decimation ─────────────────────────────────────────────────────────────────
def get_max_pts():
    pw = state.get("canvas")
    if pw:
        try:
            w = pw.width()
            if w > 100:
                return max(MAX_PTS, w)
        except Exception as e:
            _dbg(1, f"dsp.get_max_pts swallowed: {e}")
    return MAX_PTS


def display_decimate(times, data, max_pts=MAX_PTS):
    """Min/max envelope decimation — vectorized numpy, no Python loop."""
    n = len(data)
    if n <= max_pts:
        return times, data
    n_blocks   = max_pts // 2
    block_size = max(1, n // n_blocks)
    trim       = (n // block_size) * block_size
    nb         = trim // block_size

    d_blk = data[:trim].reshape(nb, block_size)
    t_blk = times[:trim].reshape(nb, block_size)

    imin = np.argmin(d_blk, axis=1)
    imax = np.argmax(d_blk, axis=1)
    rows = np.arange(nb)

    t_mn = t_blk[rows, imin];  d_mn = d_blk[rows, imin]
    t_mx = t_blk[rows, imax];  d_mx = d_blk[rows, imax]

    swap      = imin > imax
    t_out     = np.empty(nb * 2, dtype=times.dtype)
    d_out     = np.empty(nb * 2, dtype=data.dtype)
    t_out[0::2] = np.where(swap, t_mx, t_mn)
    t_out[1::2] = np.where(swap, t_mn, t_mx)
    d_out[0::2] = np.where(swap, d_mx, d_mn)
    d_out[1::2] = np.where(swap, d_mn, d_mx)
    return t_out, d_out


# ── Trace processing pipeline ──────────────────────────────────────────────────
def process_trace(tr, freqmin, freqmax):
    _sid = slot_id(tr)
    _sta = tr.stats.station
    _resp_stas  = state.get("resp_stas")
    _apply_resp = (
        state.get("remove_response")
        and _inventory[0] is not None
        and (_resp_stas is None or _sta in _resp_stas)
    )

    # Fast path: filter-only (no response removal) — skip tr.copy()
    # and work directly on numpy arrays with scipy.  ~3× faster per trace.
    raw = _raw_trace_data.get(_sid)
    nyq = tr.stats.sampling_rate / 2.0
    # Filter type from the corners: both > 0 → bandpass, only low → highpass,
    # only high → lowpass, neither (or invalid) → no filter.
    if freqmin > 0 and 0 < freqmax < nyq and freqmax > freqmin:
        _btype = 'band'
    elif freqmin > 0 and freqmax <= 0 and freqmin < nyq:
        _btype = 'highpass'
    elif freqmin <= 0 and 0 < freqmax < nyq:
        _btype = 'lowpass'
    else:
        _btype = None

    if not _apply_resp and _btype:
        data = raw.copy() if raw is not None and len(raw) == tr.stats.npts else tr.data.copy()
        data = data.astype(np.float64)
        # Cosine taper (5%)
        n = len(data)
        ntap = max(1, int(n * 0.05))
        taper = 0.5 - 0.5 * np.cos(np.pi * np.arange(ntap) / ntap)
        data[:ntap] *= taper
        data[-ntap:] *= taper[::-1]
        # Butterworth bandpass — poles and causal/zerophase from state
        from scipy.signal import butter, sosfiltfilt, sosfilt
        _poles = state.get("filter_poles", 4)
        _causal = state.get("filter_causal", False)
        if _btype == 'band':
            sos = butter(_poles, [freqmin / nyq, freqmax / nyq],
                         btype='band', output='sos')
        elif _btype == 'highpass':
            sos = butter(_poles, freqmin / nyq, btype='highpass', output='sos')
        else:
            sos = butter(_poles, freqmax / nyq, btype='lowpass', output='sos')
        try:
            if _causal:
                data = sosfilt(sos, data).astype(np.float32)
            else:
                data = sosfiltfilt(sos, data).astype(np.float32)
        except ValueError:
            # Trace too short for the filter padlen — return unfiltered
            data = data.astype(np.float32)
        t = tr.times("timestamp").astype(np.float64)
        # Apply relative alignment shift if active
        _shift = getattr(tr, '_time_shift', 0.0)
        if _shift:
            t = t - _shift
        _resp_peaks.pop(_sid, None)
        return t, data

    # Full path: response removal or no filter — needs ObsPy Trace object
    tf = tr.copy()
    _raw_ok = raw is not None and len(raw) == len(tf.data)
    if _raw_ok:
        tf.data = raw.copy()
    resp_removed = False
    if _c.DEBUG:
        # Summarize the inventory instead of dumping every net.sta (the
        # session inventory can hold thousands of station epochs, and this
        # line prints once per trace) — report the size and whether THIS
        # trace's station is covered, which is what actually matters here.
        _inv_s = 'None'
        if _inventory[0] is not None:
            try:
                _n_eps  = sum(len(_n.stations) for _n in _inventory[0])
                _has_me = bool(_inventory[0].select(
                    network=tf.stats.network, station=tf.stats.station))
                _inv_s = f"yes({_n_eps} sta-epochs, {_sta}:{'in' if _has_me else 'MISSING'})"
            except Exception as e:
                _dbg(1, f"dsp.process_trace swallowed: {e}")
        print(f"\n  [PT] sta={_sta} id={tf.id} "
              f"remove_resp={state.get('remove_response')} "
              f"resp_stas={state.get('resp_stas')} "
              f"inv={_inv_s} "
              f"_apply_resp={_apply_resp} "
              f"raw_snap={'yes(len='+str(len(raw))+')' if raw is not None else 'None'} "
              f"raw_used={_raw_ok} tf_len={len(tf.data)} "
              f"tf_data_absmax={float(abs(tf.data).max()):.4g}")
    if _apply_resp:
        # Detect infrasound (D instrument code = second SEED channel character)
        _chan = tf.stats.channel
        _is_infra = _is_infrasound_channel(_chan)
        _sens_only = _is_infra and state.get("infra_sensitivity_only", True)
        if _c.DEBUG:
            print(f"  [PT] {_sta}: _is_infra={_is_infra} _sens_only={_sens_only}")
        try:
            inv = _inventory[0]
            # SAC files often carry an empty or wrong location code while FDSN
            # inventories use element-specific codes (H5, I0, etc.).
            # Match the inventory the same way _compute_response does: exact
            # first, then fall back to channel-only so remove_response doesn't
            # throw a "not found" error.
            sel = inv.select(network=tf.stats.network, station=tf.stats.station,
                             location=tf.stats.location, channel=tf.stats.channel)
            if not (sel.networks and sel.networks[0].stations
                    and sel.networks[0].stations[0].channels):
                sel2 = inv.select(network=tf.stats.network, station=tf.stats.station,
                                  channel=tf.stats.channel)
                if (sel2.networks and sel2.networks[0].stations
                        and sel2.networks[0].stations[0].channels):
                    new_loc = sel2.networks[0].stations[0].channels[0].location_code
                    if _c.DEBUG:
                        print(f"  [PT] location patched {tr.id!r} → loc={new_loc!r}")
                    tf.stats.location = new_loc

            if _sens_only:
                # Sensitivity-only correction: divide by overall instrument
                # sensitivity (counts → Pa).  No deconvolution, no pre-filter.
                # If sensitivity is unavailable or zero, leave data as raw counts.
                resp = inv.get_response(tf.id, tf.stats.starttime)
                sens = resp.instrument_sensitivity.value
                if sens and sens != 0.0:
                    tf.data = tf.data.astype(np.float64) / sens
                    resp_removed = True
                else:
                    s = _sigs_ref()
                    if s:
                        try:
                            s.status.emit(
                                f"{tr.id}: sensitivity unavailable or zero "
                                f"— returning raw counts")
                        except RuntimeError as e:
                            _dbg(1, f"dsp.process_trace swallowed: {e}")
            else:
                nyq = tf.stats.sampling_rate / 2.0
                f1  = max(0.005, freqmin * 0.5)  if freqmin > 0 else 0.005
                f2  = max(0.010, freqmin * 0.8)  if freqmin > 0 else 0.010
                f3  = min(freqmax * 1.5, nyq * 0.8) if freqmax > 0 else nyq * 0.8
                f4  = min(freqmax * 2.0, nyq * 0.9) if freqmax > 0 else nyq * 0.9
                tf.remove_response(
                    inventory=inv,
                    pre_filt=(f1, f2, f3, f4),
                    output=state.get("resp_output", "VEL"),
                    water_level=60,
                )
                resp_removed = True
        except Exception as e:
            errtxt = str(e)
            if _c.DEBUG:
                print(f"  [PT] resp exception {tr.id}: {e!r}")
            if "No matching response" not in errtxt and "not found" not in errtxt.lower():
                msg = f"Response removal failed for {tr.id}: {e}"
                print(f"  {msg}")
                s = _sigs_ref()
                if s:
                    try:
                        s.status.emit(msg)
                    except RuntimeError as e:
                        _dbg(1, f"dsp.process_trace swallowed: {e}")
    if _btype:
        tf.taper(max_percentage=0.05, type="cosine")
        _corners = state.get("filter_poles", 4)
        _zeroph = not state.get("filter_causal", False)
        if _btype == 'band':
            tf.filter("bandpass", freqmin=freqmin, freqmax=freqmax,
                      corners=_corners, zerophase=_zeroph)
        elif _btype == 'highpass':
            tf.filter("highpass", freq=freqmin,
                      corners=_corners, zerophase=_zeroph)
        else:
            tf.filter("lowpass", freq=freqmax,
                      corners=_corners, zerophase=_zeroph)
    t = tf.times("timestamp").astype(np.float64)
    # Apply relative alignment shift if active
    _shift = getattr(tr, '_time_shift', 0.0)
    if _shift:
        t = t - _shift
    d = tf.data.astype(np.float32)
    if _c.DEBUG:
        print(f"  [PT] {_sta} (slot {_sid}) DONE resp_removed={resp_removed} d_absmax={float(abs(d).max()):.4g}")
    if resp_removed:
        peak = float(np.percentile(np.abs(d), 99))
        if peak > 0:
            _resp_peaks[_sid] = peak
        else:
            _resp_peaks.pop(_sid, None)
    else:
        _resp_peaks.pop(_sid, None)
    # Cache always holds physical values. Display scaling is handled by
    # _trace_scale / _trace_scales in the view layer only.
    return t, d


def filter_label(fmin, fmax) -> str:
    """Human-readable filter description: 'BP 0.5–2.0 Hz', 'HP 0.5 Hz',
    'LP 2.0 Hz', or 'no filter'."""
    if fmin > 0 and fmax > 0:
        return f"BP {fmin}\u2013{fmax} Hz"
    if fmin > 0:
        return f"HP {fmin} Hz"
    if fmax > 0:
        return f"LP {fmax} Hz"
    return "no filter"


# ── Amplitude helpers ──────────────────────────────────────────────────────────
def _amp_unit(chan=None):
    """Physical unit string for the current processing state.

    Pass the SEED channel code to get the correct unit for that channel —
    infrasound channels (char[1] == 'D') always return 'Pa' regardless of
    resp_output_display; seismic channels return the requested output unit.
    """
    if not state.get("remove_response") or _inventory[0] is None:
        return ""
    if chan and len(chan) >= 2 and chan[1].upper() == 'D':
        return "Pa"
    display_key = state.get("resp_output_display") or state.get("resp_output", "VEL")
    return {"VEL": "m/s", "DISP": "m", "ACC": "m/s²", "PRESSURE": "Pa"}.get(
        display_key, "")


def _fmt_amp(v):
    """3-significant-figure formatting, always shows sign."""
    if v == 0.0:
        return "0"
    s = f"{v:.3g}"
    return s if s.startswith("-") else f"+{s}"


# ── Inventory merge (deduplicating) ───────────────────────────────────────────
def merge_inventory(base, new):
    """
    Merge obspy Inventory `new` into `base`, skipping channel epochs that are
    exact duplicates of ones already present.

    Duplicate key: (net, sta, loc, chan, start_date, end_date).  A duplicate
    that carries a response while the existing copy has none *upgrades* the
    existing epoch in place (covers the level=channel → level=response repair
    flow).  Everything else merges as before.

    Returns the merged inventory (may be `base` mutated, or `new` if base is
    None).  Never raises — falls back to plain `base + new` on any error.
    """
    if base is None:
        return new
    if new is None:
        return base
    try:
        def _key(n, s, c):
            return (n.code, s.code, c.location_code or "", c.code,
                    str(c.start_date), str(c.end_date))

        existing = {}
        for n in base:
            for s in n:
                for c in s.channels:
                    existing[_key(n, s, c)] = c

        n_dup = n_upg = n_new = 0
        for n in new:
            kept_stas = []
            for s in n:
                kept_chas = []
                for c in s.channels:
                    k = _key(n, s, c)
                    old = existing.get(k)
                    if old is None:
                        kept_chas.append(c)
                        existing[k] = c
                        n_new += 1
                    elif old.response is None and c.response is not None:
                        old.response = c.response
                        n_upg += 1
                    else:
                        n_dup += 1
                if kept_chas:
                    s2 = s.copy()
                    s2.channels = kept_chas
                    kept_stas.append(s2)
            if kept_stas:
                n2 = n.copy()
                n2.stations = kept_stas
                # merge into an existing network of the same code if present
                match = next((bn for bn in base if bn.code == n2.code), None)
                if match is not None:
                    match.stations.extend(kept_stas)
                else:
                    base.networks.append(n2)
        if n_dup or n_upg:
            print(f"  merge_inventory: +{n_new} new channel epoch(s), "
                  f"{n_dup} duplicate(s) skipped, {n_upg} response(s) upgraded")
        return base
    except Exception as exc:
        print(f"  merge_inventory: dedup failed ({exc}) — plain merge")
        try:
            return base + new
        except Exception:
            return new


# ── Instrument response evaluation ────────────────────────────────────────────
def _compute_response(tr, output='VEL'):
    """
    Evaluate instrument response from the loaded inventory.
    Returns (freqs_hz, amp_db, phase_deg, errmsg).
    """
    inv = _inventory[0]
    if inv is None:
        return None, None, None, "no_inventory"
    try:
        # Epoch-aware: pick the inventory epoch covering the trace start
        # time so multi-epoch channels plot the right instrument.
        t_ref = getattr(tr.stats, "starttime", None)
        sel = inv.select(
            network=tr.stats.network, station=tr.stats.station,
            location=tr.stats.location, channel=tr.stats.channel,
            time=t_ref,
        )
        if not sel.networks:
            sel = inv.select(
                network=tr.stats.network, station=tr.stats.station,
                channel=tr.stats.channel, time=t_ref,
            )
        if not sel.networks and t_ref is not None:
            # No epoch covers the trace time — fall back to a timeless
            # match so at least *a* response can be shown (epoch mismatch
            # will be visible from the combo's date suffix).
            sel = inv.select(
                network=tr.stats.network, station=tr.stats.station,
                channel=tr.stats.channel,
            )
        if not (sel.networks and sel.networks[0].stations
                and sel.networks[0].stations[0].channels):
            return None, None, None, "not_in_inventory"
        chan = sel.networks[0].stations[0].channels[0]
        if chan.response is None:
            return None, None, None, "no_response_object"
        stages = getattr(chan.response, 'response_stages', None)
        if not stages:
            return (None, None, None,
                    "no_stages — inventory was fetched at level=channel "
                    "(coordinates only).  Use 'Fetch Response(s) from FDSN' "
                    "or load a response file.")
        dt         = 1.0 / tr.stats.sampling_rate
        # Choose nfft to reach ~1 mHz as the lowest displayed frequency —
        # sufficient for all IMS / broadband purposes.  Hard cap at 2**17
        # (131 072 points) to keep the GUI-thread evalresp call fast even
        # for low-sample-rate channels (20 sps infrasound gives 2M without cap).
        fmin_target = 1e-3
        nfft = min(2 ** 17,
                   max(2 ** 14,
                       int(2 ** np.ceil(np.log2(1.0 / (dt * fmin_target))))))
        # Use "DEF" to get the raw counts/unit response for display — this
        # matches what IRIS shows (flat passband in counts/Pa etc.) without
        # applying any velocity/displacement frequency-domain correction.
        cpx, freqs = chan.response.get_evalresp_response(
            t_samp=dt, nfft=nfft, output="DEF")
        mask  = freqs > 0
        freqs = freqs[mask];  cpx = cpx[mask]
        gain  = np.abs(cpx)          # linear counts/unit
        phase = np.angle(cpx, deg=True)
        return freqs, gain, phase, None
    except Exception as e:
        return None, None, None, str(e)


# ── Welch PSD worker (runs in background thread) ───────────────────────────────
def _compute_psd_data(data, fs, output, removed, trace_id, duration, dlg_id):
    """
    Compute Welch PSD on pre-prepared data (already trimmed, already in the
    correct physical units if response was removed).  Returns a result dict
    delivered via _sigs.psd_done.

    Per-segment PSDs are retained (SAC2PSD approach) so the dialog can show
    segment statistics: mean ± 1σ and empirical CDF percentile bands
    (5/20/40/50/60/80/95 %), all computed per frequency bin in dB space.
    """
    import scipy.signal as _ss
    try:
        # data may be a single array or a list of arrays (pooled scopes).
        # Segments from every array are pooled into one distribution, using a
        # common segment length so all arrays share the same frequency grid.
        arrs = data if isinstance(data, (list, tuple)) else [data]
        arrs = [np.asarray(a, dtype=np.float64) for a in arrs if len(a) >= 64]
        if not arrs:
            return {"dlg_id": dlg_id, "error": "Window too short (< 64 samples)."}
        minlen = min(len(a) for a in arrs)
        seg    = min(minlen, max(256, 2 ** int(np.log2(minlen / 4 + 1))))
        # One PSD per segment (columns of Sxx) — mean over segments below is
        # identical to scipy.signal.welch with the same window/overlap.
        seg_blocks = []
        for a in arrs:
            freqs, _t_segs, _S = _ss.spectrogram(
                a, fs=fs, window='hann', nperseg=seg, noverlap=seg // 2,
                detrend='constant', scaling='density', mode='psd')
            seg_blocks.append(_S)
        psd_segs = np.concatenate(seg_blocks, axis=1)
        mask  = freqs > 0
        freqs = freqs[mask]
        psd_segs = psd_segs[mask, :]          # [nfreq, nsegs] linear PSD
        nsegs = psd_segs.shape[1]
        psd   = psd_segs.mean(axis=1)         # Welch-equivalent mean

        # Convert seismic PSD to displacement dB re 1 nm²/Hz (SAC2PSD convention).
        # Infrasound (PRESSURE) stays as dB re 1 Pa²/Hz.  Same conversion is
        # applied per segment (column) via broadcasting.
        twopi_f = 2.0 * np.pi * freqs
        if output == 'VEL':
            # velocity (m/s)²/Hz → displacement nm²/Hz: divide by (2πf)², scale m²→nm²
            conv = 1e18 / (twopi_f ** 2)
        elif output == 'DISP':
            # displacement m²/Hz → nm²/Hz
            conv = np.full_like(freqs, 1e18)
        elif output == 'ACC':
            # acceleration (m/s²)²/Hz → displacement nm²/Hz: divide by (2πf)⁴
            conv = 1e18 / (twopi_f ** 4)
        else:
            # PRESSURE / COUNTS — no unit conversion
            conv = np.ones_like(freqs)
        psd_db  = 10.0 * np.log10(np.maximum(psd * conv, 1e-300))
        db_segs = 10.0 * np.log10(np.maximum(psd_segs * conv[:, None], 1e-300))

        # Segment statistics in dB space (per frequency bin).  mean_db is the
        # dB-space mean — consistent with the CDF percentile bands, unlike
        # psd_db (linear Welch mean) which outlier segments pull upward.
        mean_db = db_segs.mean(axis=1)
        if nsegs > 1:
            std_db = db_segs.std(axis=1, ddof=1)
        else:
            std_db = np.zeros_like(psd_db)
        _pcts  = (5, 20, 40, 50, 60, 80, 95)
        pct_arr = np.percentile(db_segs, _pcts, axis=1)
        pct_db  = {p: pct_arr[i] for i, p in enumerate(_pcts)}

        return {
            "dlg_id":   dlg_id,
            "freqs":    freqs,
            "psd_db":   psd_db,
            "mean_db":  mean_db,
            "std_db":   std_db,
            "pct_db":   pct_db,
            "nsegs":    nsegs,
            "seg_len":  seg / fs,          # Welch segment length, seconds
            "output":   output,
            "trace_id": trace_id,
            "duration": duration,
            "removed":  removed,
        }
    except Exception as exc:
        return {"dlg_id": dlg_id, "error": str(exc)}


# ── Peterson noise curves ──────────────────────────────────────────────────────
def _peterson_curves(output):
    """
    Return (f_nlnm, db_nlnm, f_nhnm, db_nhnm) in dB re 1 nm²/Hz displacement.

    Peterson (1993) models are defined as dB re 1 (m/s²)²/Hz.  We always
    convert to displacement nm²/Hz so the overlay aligns with _compute_psd_data:
      acc → disp:  subtract 40·log10(2πf)
      m²  → nm²:   add 10·log10(10^18) = +180
    """
    if output == "PRESSURE":
        return None, None, None, None
    try:
        from obspy.signal.spectral_estimation import get_nlnm, get_nhnm
        pnl, dnl = get_nlnm()
        pnh, dnh = get_nhnm()
    except Exception:
        return None, None, None, None
    f_nl = 1.0 / pnl;  f_nh = 1.0 / pnh
    idx_nl = np.argsort(f_nl);  f_nl = f_nl[idx_nl];  dnl = dnl[idx_nl]
    idx_nh = np.argsort(f_nh);  f_nh = f_nh[idx_nh];  dnh = dnh[idx_nh]
    # Convert to displacement dB re 1 nm²/Hz (matches SAC2PSD convention)
    off_nl = -40.0 * np.log10(2.0 * np.pi * f_nl) + 180.0
    off_nh = -40.0 * np.log10(2.0 * np.pi * f_nh) + 180.0
    return f_nl, dnl + off_nl, f_nh, dnh + off_nh


# ── Channel type detection ─────────────────────────────────────────────────────
def _is_infrasound_channel(chan):
    """Pressure-sensor channel?  See constants.is_pressure_chan."""
    from .constants import is_pressure_chan
    return is_pressure_chan(chan)


# ── Infrasound noise models ────────────────────────────────────────────────────
def _bowman_curves():
    """
    Bowman, Baker & Bahavar (2005), GRL 32, L09803, Figure 6 — preliminary
    infrasound low- and high-noise models (heavy red / heavy blue curves).
    Digitized from the published figure (+/-1-2 dB), 0.03-7 Hz only (the
    band the paper covers).  Units: dB re 1 Pa^2/Hz (the paper's PSD is
    power; the figure's "Pascals/Hz" axis label omits the square).
    Returns (f_lo, db_lo, f_hi, db_hi).
    """
    f = np.array([0.03, 0.04, 0.05, 0.07, 0.1, 0.13, 0.15, 0.18, 0.2, 0.25,
                  0.3, 0.4, 0.5, 0.7, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 7.0])
    db_lo = np.array([-28.6, -32.4, -36.1, -42.0, -45.4, -42.4, -41.2, -40.5,
                      -40.8, -43.0, -45.9, -50.6, -53.8, -60.3, -68.1, -75.1,
                      -79.5, -85.5, -89.1, -90.9, -92.1])
    db_hi = np.array([23.2, 21.8, 19.8, 15.5, 9.2, 5.9, 4.2, 1.7, -0.2, -5.0,
                      -8.4, -11.1, -12.1, -14.6, -17.8, -20.7, -22.7, -24.9,
                      -26.6, -27.2, -27.2])
    return f, db_lo, f.copy(), db_hi


def _idc_infra_curves():
    """
    IDC infrasound global low- and high-noise models (Brown et al.), as
    tabulated in ObsPy (obspy.signal.spectral_estimation).  ObsPy returns
    (period_s, dB re 1 Pa^2/Hz) in increasing period; converted here to
    increasing frequency.  Returns (f_lo, db_lo, f_hi, db_hi), or None if
    this ObsPy version lacks the models.
    """
    try:
        from obspy.signal.spectral_estimation import (
            get_idc_infra_low_noise, get_idc_infra_hi_noise)
    except ImportError:
        return None
    p_lo, db_lo = get_idc_infra_low_noise()
    p_hi, db_hi = get_idc_infra_hi_noise()
    o_lo = np.argsort(1.0 / np.asarray(p_lo))
    o_hi = np.argsort(1.0 / np.asarray(p_hi))
    return ((1.0 / np.asarray(p_lo))[o_lo], np.asarray(db_lo)[o_lo],
            (1.0 / np.asarray(p_hi))[o_hi], np.asarray(db_hi)[o_hi])


def _marty_curves():
    """
    Marty (2019) IMS infrasound network noise characterization (approximate digitization).
    Returns (freqs_hz, db_pa2_hz) in dB re 1 Pa²/Hz.
    Reference: Marty, J. (2019), The IMS infrasound network: current status and
    technological developments, in Infrasound Monitoring for Atmospheric Studies
    (2nd ed.), Springer, doi:10.1007/978-3-319-75140-5_1 (see CREDITS.md).
    """
    f  = np.array([0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0])
    db = np.array([-5.0, -12.0, -20.0, -32.0, -43.0, -52.0, -60.0,
                   -65.0, -70.0, -75.0, -79.0])
    return f, db


def _wenz_curves():
    """
    Approximate parametrization of the Wenz (1962) ocean ambient noise curves.
    Returns (f_lo, db_lo, f_hi, db_hi) in dB re 1 Pa²/Hz for hydrophone PSDs.

    Components (dB re 1 µPa²/Hz, f in kHz), intensity-summed:
      turbulence: 17 - 30·log10(f)
      shipping:   40 + 20(s-0.5) + 26·log10(f) - 60·log10(f+0.03)
      wind:       50 + 7.5·√w + 20·log10(f) - 40·log10(f+0.4)
      thermal:    -15 + 20·log10(f)
    lo = quiet (shipping s=0, wind w=0 m/s); hi = heavy shipping (s=1) +
    high wind (w=15 m/s).  Converted to Pa²/Hz by subtracting 120 dB.
    """
    f_hz = np.logspace(np.log10(0.01), np.log10(100.0), 60)
    fk = f_hz / 1000.0  # kHz

    def _level(s, w):
        turb = 17.0 - 30.0 * np.log10(fk)
        ship = 40.0 + 20.0 * (s - 0.5) + 26.0 * np.log10(fk) \
               - 60.0 * np.log10(fk + 0.03)
        wind = 50.0 + 7.5 * np.sqrt(w) + 20.0 * np.log10(fk) \
               - 40.0 * np.log10(fk + 0.4)
        therm = -15.0 + 20.0 * np.log10(fk)
        total = 10.0 * np.log10(10.0 ** (turb / 10.0) + 10.0 ** (ship / 10.0)
                                + 10.0 ** (wind / 10.0) + 10.0 ** (therm / 10.0))
        return total - 120.0  # µPa²/Hz → Pa²/Hz

    return f_hz, _level(0.0, 0.0), f_hz.copy(), _level(1.0, 15.0)


def _microbarom_band():
    """Return (f_low_hz, f_high_hz) for the microbarom frequency band."""
    return 0.1, 0.4


def _raspet_stub(g2s_path=None):
    """
    Raspet et al. wind noise model stub.
    Requires an NCPA-format G2S/GFS profile. Returns (None, message_str).
    """
    if g2s_path is None:
        return None, ("Raspet model requires an NCPA-format G2S/GFS profile ")
    return None, f"Raspet stub — (profile: {g2s_path})"


# ── TDOA helper (Szuberla & Olson 2004) ──────────────────────────────────────
def _tdoa_solution(data, xs_ok, ys_ok, dt_est, fmin, fmax):
    """
    TDOA slowness estimate via GCC-PHAT cross-correlation and least squares.

    Parameters
    ----------
    data     : (n_sta, npts) windowed, demeaned, tapered waveform array
    xs_ok    : (n_sta,) East offsets in km from array centroid
    ys_ok    : (n_sta,) North offsets in km from array centroid
    dt_est   : sample interval in seconds
    fmin, fmax : passband for GCC-PHAT whitening

    Returns
    -------
    dict with sx, sy, cov (2×2 covariance), ellipse_a95, ellipse_b95,
    ellipse_angle_deg — or None on failure.
    """
    n_ok  = data.shape[0]
    npts  = data.shape[1]
    specs = np.fft.rfft(data, axis=1)

    # Max physically possible lag: largest inter-element distance × a
    # generous max slowness of 10 s/km (covers deep infrasound).
    _dists = [float(np.hypot(xs_ok[i] - xs_ok[j], ys_ok[i] - ys_ok[j]))
              for i in range(n_ok) for j in range(i + 1, n_ok)]
    _max_lag_s = max(_dists) * 10.0 if _dists else 1.0
    _max_lag_n = int(np.ceil(_max_lag_s / dt_est))

    delays, dx_list, dy_list = [], [], []
    for i in range(n_ok):
        for j in range(i + 1, n_ok):
            # GCC-PHAT cross-correlation (full bandwidth — no bandpass
            # zeroing; PHAT whitening handles spectral weighting and the
            # full bandwidth gives an unambiguous sharp peak).
            gcc = specs[i] * specs[j].conj()
            gcc_amp = np.abs(gcc);  gcc_amp[gcc_amp == 0] = 1.0
            gcc_phat = gcc / gcc_amp
            cc = np.fft.irfft(gcc_phat, n=npts)

            # Circular shift so lag=0 is centred
            half = npts // 2
            cc_sh = np.concatenate([cc[half:], cc[:half]])
            lags  = np.arange(-half, npts - half) * dt_est

            # Restrict search to physically possible lags
            centre = half
            lo = max(0, centre - _max_lag_n)
            hi = min(len(cc_sh), centre + _max_lag_n + 1)
            pk = lo + int(np.argmax(cc_sh[lo:hi]))

            # Sub-sample quadratic interpolation
            if 0 < pk < len(cc_sh) - 1:
                a, b, c = cc_sh[pk - 1], cc_sh[pk], cc_sh[pk + 1]
                d2 = a - 2 * b + c
                off = 0.5 * (a - c) / d2 if abs(d2) > 1e-30 else 0.0
                tau = lags[pk] + off * dt_est
            else:
                tau = lags[pk]

            delays.append(tau)
            dx_list.append(xs_ok[j] - xs_ok[i])
            dy_list.append(ys_ok[j] - ys_ok[i])

    G       = np.column_stack([dx_list, dy_list])
    tau_obs = np.array(delays)

    # Least-squares inversion for slowness vector
    res   = np.linalg.lstsq(G, tau_obs, rcond=None)
    s_vec = res[0]                            # [sx, sy]
    sx, sy = float(s_vec[0]), float(s_vec[1])

    # Covariance from residuals
    tau_pred  = G @ s_vec
    residuals = tau_obs - tau_pred
    n_pairs   = len(delays)
    if n_pairs > 2:
        sigma2 = float(np.sum(residuals ** 2) / (n_pairs - 2))
        try:
            cov = sigma2 * np.linalg.inv(G.T @ G)
        except np.linalg.LinAlgError:
            cov = sigma2 * np.linalg.pinv(G.T @ G)
    else:
        cov = np.eye(2) * 1e-6

    # 95 % confidence ellipse (χ² with 2 DOF → 5.991)
    eigvals, eigvecs = np.linalg.eigh(cov)
    eigvals = np.maximum(eigvals, 0.0)        # guard negative from rounding
    a95   = float(np.sqrt(5.991 * eigvals[1]))
    b95   = float(np.sqrt(5.991 * eigvals[0]))
    angle = float(np.degrees(np.arctan2(eigvecs[1, 1], eigvecs[0, 1])))

    return {
        "sx": sx, "sy": sy,
        "cov": cov,
        "ellipse_a95": a95, "ellipse_b95": b95,
        "ellipse_angle_deg": angle,
    }


def compute_tdoa(traces, t0, t1, fmin, fmax):
    """Run TDOA only (no FK map) — for the checkbox overlay.

    Returns the _tdoa_solution dict (with negated sx/sy for back-azimuth
    convention) or None on failure.
    """
    valid = []
    for tr in traces:
        try:
            stla = float(tr.stats.sac["stla"])
            stlo = float(tr.stats.sac["stlo"])
            valid.append((tr, stla, stlo))
        except (AttributeError, KeyError):
            pass
    if len(valid) < 2:
        return None
    lats = np.array([v[1] for v in valid])
    lons = np.array([v[2] for v in valid])
    lat0, lon0 = lats.mean(), lons.mean()
    KM_DEG = 111.195
    xs = (lons - lon0) * KM_DEG * np.cos(np.radians(lat0))
    ys = (lats - lat0) * KM_DEG

    segs = [];  dt_est = None
    for tr, _, _ in valid:
        t = tr.times("timestamp").astype(np.float64)
        d = tr.data.astype(np.float64)
        if len(d) != len(t):
            n = min(len(t), len(d)); t, d = t[:n], d[:n]
        mask = (t >= t0) & (t <= t1)
        if mask.sum() < 8:
            segs.append(None); continue
        seg = d[mask].copy(); seg -= seg.mean()
        n = len(seg)
        seg *= 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n) / max(n - 1, 1))
        if dt_est is None:
            dt_est = float(tr.stats.delta)
        segs.append(seg)

    if dt_est is None:
        return None
    lengths = [len(s) for s in segs if s is not None]
    if not lengths or min(lengths) < 8:
        return None
    npts   = min(lengths)
    ok_idx = [i for i in range(len(valid)) if segs[i] is not None]
    if len(ok_idx) < 2:
        return None
    data  = np.array([segs[i][:npts] for i in ok_idx], dtype=np.float64)
    xs_ok = xs[np.array(ok_idx)]
    ys_ok = ys[np.array(ok_idx)]
    sol = _tdoa_solution(data, xs_ok, ys_ok, dt_est, fmin, fmax)
    return sol


# ── FK beamforming (background worker) ────────────────────────────────────────
def _compute_fk(traces, t0, t1, fmin, fmax, smax, ds, method="bartlett"):
    """
    Plane-wave beamforming.

    Parameters
    ----------
    method : str
        "bartlett" — phase-only delay-and-sum (default, fast)
        "tdoa"     — Least-squares cross-correlation delays
                     (Bartlett steers the map; TDOA gives peak/ellipse)

    Returns a result dict or None on failure.
    """
    valid = []
    for tr in traces:
        try:
            stla = float(tr.stats.sac["stla"])
            stlo = float(tr.stats.sac["stlo"])
            valid.append((tr, stla, stlo))
        except (AttributeError, KeyError) as e:
            _dbg(1, f"dsp._compute_fk swallowed: {e}")
    if len(valid) < 2:
        return None

    lats = np.array([v[1] for v in valid])
    lons = np.array([v[2] for v in valid])
    lat0 = lats.mean();  lon0 = lons.mean()

    KM_DEG = 111.195
    xs = (lons - lon0) * KM_DEG * np.cos(np.radians(lat0))
    ys = (lats - lat0) * KM_DEG

    segs = [];  dt_est = None
    for tr, _, _ in valid:
        t = tr.times("timestamp").astype(np.float64)
        d = tr.data.astype(np.float64)
        if len(d) != len(t):
            n = min(len(t), len(d))
            t, d = t[:n], d[:n]
        mask = (t >= t0) & (t <= t1)
        if mask.sum() < 8:
            segs.append(None);  continue
        seg = d[mask].copy();  seg -= seg.mean()
        n = len(seg)
        win = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n) / max(n - 1, 1))
        seg *= win
        if dt_est is None:
            dt_est = float(tr.stats.delta)
        segs.append(seg)

    if dt_est is None:
        return None
    lengths = [len(s) for s in segs if s is not None]
    if not lengths or min(lengths) < 8:
        return None
    npts   = min(lengths)
    ok_idx = [i for i in range(len(valid)) if segs[i] is not None]
    if len(ok_idx) < 2:
        return None

    data  = np.array([segs[i][:npts] for i in ok_idx], dtype=np.float64)
    xs_ok = xs[np.array(ok_idx)]
    ys_ok = ys[np.array(ok_idx)]
    n_ok  = len(ok_idx)

    freqs  = np.fft.rfftfreq(npts, d=dt_est)
    fspec  = np.fft.rfft(data, axis=1)
    fmask  = (freqs >= fmin) & (freqs <= fmax)
    if fmask.sum() == 0:
        return None
    fspec_f   = fspec[:, fmask]
    freqs_sel = freqs[fmask]

    twopi_f = 2.0 * np.pi * freqs_sel
    nf      = len(freqs_sel)

    # Bartlett steers the map for both methods ("tdoa" adds the least-squares
    # peak / ellipse afterwards).
    amp = np.abs(fspec_f);  amp[amp == 0] = 1.0
    fspec_n = fspec_f / amp

    def _steer(sx_vals, sy_vals):
        """Compute Bartlett FK power on an arbitrary (sy, sx) grid."""
        nsx = len(sx_vals)
        nsy = len(sy_vals)
        pwr = np.zeros((nsy, nsx), dtype=np.float64)
        phase_sx_all = (twopi_f[None, None, :]
                        * xs_ok[:, None, None]
                        * sx_vals[None, :, None])
        exp_sx_all = np.exp(-1j * phase_sx_all)
        for i_sy, sy in enumerate(sy_vals):
            exp_sy  = np.exp(-1j * twopi_f[None, :] * ys_ok[:, None] * sy)
            exp_tot = exp_sx_all * exp_sy[:, None, :]
            beam    = (fspec_n[:, None, :] * exp_tot).sum(axis=0)
            pwr[i_sy, :] = (np.abs(beam) ** 2).sum(axis=1)
        pwr /= float(n_ok * nf)
        return pwr

    # ── Two-pass grid search: coarse background + fine peak patch ──────────
    s_vals = np.arange(-smax, smax + ds * 0.5, ds)
    ns     = len(s_vals)

    # Background block count: ~150 blocks/axis keeps the map visually smooth
    # (50 was visibly blocky at teleseismic smax/ds settings) while the
    # vectorized coarse pass stays cheap.
    _coarse_mult = max(2, int(np.ceil(ns / 150.0)))
    coarse_ds    = ds * _coarse_mult
    coarse_vals = np.arange(-smax, smax + coarse_ds * 0.5, coarse_ds)
    coarse_pwr  = _steer(coarse_vals, coarse_vals)
    c_isy, c_isx = np.unravel_index(np.argmax(coarse_pwr), coarse_pwr.shape)
    cpeak_sx = float(coarse_vals[c_isx])
    cpeak_sy = float(coarse_vals[c_isy])

    cx_idx = np.clip(np.searchsorted(coarse_vals, s_vals + coarse_ds * 0.5) - 1,
                     0, len(coarse_vals) - 1)
    cy_idx = np.clip(np.searchsorted(coarse_vals, s_vals + coarse_ds * 0.5) - 1,
                     0, len(coarse_vals) - 1)
    power = coarse_pwr[np.ix_(cy_idx, cx_idx)]

    fine_hw  = coarse_ds * 3.0
    fine_lo_x = max(-smax, cpeak_sx - fine_hw)
    fine_hi_x = min( smax, cpeak_sx + fine_hw)
    fine_lo_y = max(-smax, cpeak_sy - fine_hw)
    fine_hi_y = min( smax, cpeak_sy + fine_hw)
    fine_sx = np.arange(fine_lo_x, fine_hi_x + ds * 0.5, ds)
    fine_sy = np.arange(fine_lo_y, fine_hi_y + ds * 0.5, ds)
    fine_pwr = _steer(fine_sx, fine_sy)

    ix0 = int(round((fine_lo_x - s_vals[0]) / ds))
    iy0 = int(round((fine_lo_y - s_vals[0]) / ds))
    ix0 = max(0, ix0)
    iy0 = max(0, iy0)
    nfx = min(len(fine_sx), ns - ix0)
    nfy = min(len(fine_sy), ns - iy0)
    power[iy0:iy0+nfy, ix0:ix0+nfx] = fine_pwr[:nfy, :nfx]

    # ── Peak finding with quadratic interpolation (on fine patch) ─────────
    fine_patch = power[iy0:iy0+nfy, ix0:ix0+nfx]
    fp_isy, fp_isx = np.unravel_index(np.argmax(fine_patch), fine_patch.shape)
    pk_isy = iy0 + fp_isy
    pk_isx = ix0 + fp_isx

    if 0 < pk_isx < ns - 1:
        a, b, c = power[pk_isy, pk_isx-1], power[pk_isy, pk_isx], power[pk_isy, pk_isx+1]
        d2 = a - 2*b + c
        peak_sx = float(s_vals[pk_isx] + (0.5*(a - c)/d2 if abs(d2) > 1e-30 else 0.0) * ds)
    else:
        peak_sx = float(s_vals[pk_isx])
    if 0 < pk_isy < ns - 1:
        a, b, c = power[pk_isy-1, pk_isx], power[pk_isy, pk_isx], power[pk_isy+1, pk_isx]
        d2 = a - 2*b + c
        peak_sy = float(s_vals[pk_isy] + (0.5*(a - c)/d2 if abs(d2) > 1e-30 else 0.0) * ds)
    else:
        peak_sy = float(s_vals[pk_isy])

    slow    = float(np.hypot(peak_sx, peak_sy))
    speed   = (1000.0 / slow) if slow > 1e-6 else np.inf
    baz_deg = float(np.degrees(np.arctan2(peak_sx, peak_sy)) % 360)

    peak_power = float(power[pk_isy, pk_isx])
    _flat = power.ravel()
    _other = _flat[_flat != peak_power]
    mean_bg = float(np.mean(_other)) if len(_other) > 0 else float(np.mean(_flat))
    snr = peak_power / mean_bg if mean_bg > 0 else 1.0

    # ── Least-squares solution (for method="tdoa" or checkbox overlay) ────
    tdoa = None
    if method == "tdoa":
        tdoa = _tdoa_solution(data, xs_ok, ys_ok, dt_est, fmin, fmax)
        if tdoa is not None:
            peak_sx = tdoa["sx"]
            peak_sy = tdoa["sy"]
            slow    = float(np.hypot(peak_sx, peak_sy))
            speed   = (1000.0 / slow) if slow > 1e-6 else np.inf
            baz_deg = float(np.degrees(np.arctan2(peak_sx, peak_sy)) % 360)

    out = {
        "power": power, "s_vals": s_vals,
        "peak_sx": peak_sx, "peak_sy": peak_sy,
        "baz_deg": baz_deg, "slow": slow, "speed": speed,
        "snr": snr, "method": method,
        "n_sta": n_ok, "n_freq": int(fmask.sum()),
        "fmin": float(fmin), "fmax": float(fmax),
        "smax": float(smax), "ds": float(ds),
        "traces": [valid[i][0] for i in ok_idx],
    }
    if tdoa is not None:
        out["tdoa"] = tdoa
    return out


# ── Narrowband FK sweep ───────────────────────────────────────────────────────
def _narrowband_fk_sweep(traces, geometry, t0, t1,
                         n_bands=50, fmin=0.5, fmax=5.0,
                         smax=0.004, ds=0.0001):
    """
    Filter each trace into narrow bands and run _compute_fk for each.

    Parameters
    ----------
    traces   : list of obspy Traces (array elements)
    geometry : ignored — coordinates come from trace SAC headers (same as _compute_fk)
    t0, t1   : analysis window (epoch seconds)
    n_bands  : number of narrow bands between fmin and fmax
    fmin, fmax : frequency range (Hz)
    smax, ds : slowness grid parameters (s/km)

    Returns
    -------
    (center_freqs, peak_velocities, peak_bazs, peak_powers)
    peak_velocity in m/s = 1000 / peak_slowness_s_per_km
    """

    edges = np.linspace(fmin, fmax, n_bands + 1)
    centers = 0.5 * (edges[:-1] + edges[1:])

    peak_vels = np.full(n_bands, np.nan)
    peak_bazs = np.full(n_bands, np.nan)
    peak_pows = np.full(n_bands, np.nan)

    for i in range(n_bands):
        f_lo = float(edges[i])
        f_hi = float(edges[i + 1])
        if f_hi <= f_lo:
            continue

        result = _compute_fk(traces, t0, t1, f_lo, f_hi, smax, ds,
                             method="bartlett")
        if result is None:
            continue

        slow = result["slow"]
        peak_vels[i] = (1000.0 / slow) if slow > 1e-6 else np.inf
        peak_bazs[i] = result["baz_deg"]
        peak_pows[i] = float(result["power"].max())

    return centers, peak_vels, peak_bazs, peak_pows


# ── CSDM eigenvalues ─────────────────────────────────────────────────────────
def _csdm_eigenvalues(traces, geometry, t0, t1, nperseg=256):
    """
    Cross-spectral density matrix eigendecomposition.

    Parameters
    ----------
    traces   : list of obspy Traces (array elements)
    geometry : ignored — not needed for spectral computation
    t0, t1   : analysis window (epoch seconds)
    nperseg  : FFT segment length for scipy.signal.csd

    Returns
    -------
    (freqs, eigenvalues_matrix)  shape (n_freq, n_elements) sorted descending
    """
    from scipy.signal import csd

    # Extract windowed data
    segs = []
    sr = None
    for tr in traces:
        t = tr.times("timestamp").astype(np.float64)
        d = tr.data.astype(np.float64)
        if len(d) != len(t):
            n = min(len(t), len(d)); t, d = t[:n], d[:n]
        mask = (t >= t0) & (t <= t1)
        if mask.sum() < nperseg:
            return None, None
        seg = d[mask].copy()
        seg -= seg.mean()
        segs.append(seg)
        if sr is None:
            sr = float(tr.stats.sampling_rate)

    if sr is None or len(segs) < 2:
        return None, None

    n_elem = len(segs)
    n_min = min(len(s) for s in segs)
    segs = [s[:n_min] for s in segs]

    # Compute CSDM: C[i,j] at each frequency
    freqs = None
    csdm = None
    for i in range(n_elem):
        for j in range(i, n_elem):
            f, Pxy = csd(segs[i], segs[j], fs=sr, nperseg=min(nperseg, n_min),
                         noverlap=min(nperseg, n_min) // 2, window='hann')
            if freqs is None:
                nf = len(f)
                freqs = f
                csdm = np.zeros((nf, n_elem, n_elem), dtype=np.complex128)
            csdm[:, i, j] = Pxy
            if i != j:
                csdm[:, j, i] = Pxy.conj()

    # Eigendecompose at each frequency
    eigvals_matrix = np.zeros((nf, n_elem), dtype=np.float64)
    for k in range(nf):
        ev = np.linalg.eigvalsh(csdm[k])
        eigvals_matrix[k] = np.sort(np.abs(ev))[::-1]

    return freqs, eigvals_matrix


# ── Neidell-Taner semblance ──────────────────────────────────────────────────
def _compute_semblance(traces, geometry, t0, t1, baz, slowness,
                       win_sec=2.0, step_sec=0.1):
    """
    Neidell-Taner semblance for a fixed back-azimuth and slowness.

    Parameters
    ----------
    traces     : list of obspy Traces (array elements with SAC coords)
    geometry   : ignored — uses SAC stla/stlo
    t0, t1     : analysis window (epoch seconds)
    baz        : back-azimuth (degrees)
    slowness   : slowness (s/km)
    win_sec    : sliding window length (seconds)
    step_sec   : sliding window step (seconds)

    Returns
    -------
    (time_centers, semblance_values)  semblance 0-1
    """
    # Get element coordinates and data
    valid = []
    for tr in traces:
        try:
            stla = float(tr.stats.sac["stla"])
            stlo = float(tr.stats.sac["stlo"])
            valid.append((tr, stla, stlo))
        except (AttributeError, KeyError):
            pass
    if len(valid) < 2:
        return None, None

    lats = np.array([v[1] for v in valid])
    lons = np.array([v[2] for v in valid])
    lat0, lon0 = lats.mean(), lons.mean()
    KM_DEG = 111.195
    xs = (lons - lon0) * KM_DEG * np.cos(np.radians(lat0))
    ys = (lats - lat0) * KM_DEG

    # Slowness vector from baz
    baz_rad = np.radians(baz)
    sx = slowness * np.sin(baz_rad)
    sy = slowness * np.cos(baz_rad)

    # Extract data and compute delays
    sr = float(valid[0][0].stats.sampling_rate)
    delays_samp = np.zeros(len(valid), dtype=np.int64)
    data_list = []
    for i, (tr, _, _) in enumerate(valid):
        t = tr.times("timestamp").astype(np.float64)
        d = tr.data.astype(np.float64)
        if len(d) != len(t):
            n = min(len(t), len(d)); t, d = t[:n], d[:n]
        mask = (t >= t0) & (t <= t1)
        if mask.sum() < 10:
            return None, None
        data_list.append(d[mask].copy())
        delay_sec = xs[i] * sx + ys[i] * sy
        delays_samp[i] = int(round(delay_sec * sr))

    n_elem = len(valid)
    n_min = min(len(d) for d in data_list)
    data_list = [d[:n_min] for d in data_list]

    win_samp = int(win_sec * sr)
    step_samp = max(1, int(step_sec * sr))
    if win_samp < 4:
        win_samp = 4

    n_windows = max(1, (n_min - win_samp) // step_samp)
    t_ref = t0
    time_centers = np.zeros(n_windows)
    semblance = np.zeros(n_windows)

    for wi in range(n_windows):
        i0 = wi * step_samp
        i1 = i0 + win_samp
        if i1 > n_min:
            break
        time_centers[wi] = t_ref + (i0 + i1) / (2.0 * sr)

        # Beam-aligned semblance
        sum_shifted = np.zeros(win_samp, dtype=np.float64)
        sum_sq = 0.0
        for ei in range(n_elem):
            si = i0 - delays_samp[ei]
            ei_end = si + win_samp
            if si < 0 or ei_end > n_min:
                seg = np.zeros(win_samp)
            else:
                seg = data_list[ei][si:ei_end]
            sum_shifted += seg
            sum_sq += float(np.sum(seg ** 2))

        num = float(np.sum(sum_shifted ** 2))
        den = n_elem * sum_sq
        semblance[wi] = num / den if den > 0 else 0.0

    # Estimate noise floor empirically: compute semblance at BAZ+90°
    # (perpendicular to signal — should be incoherent)
    sx_perp = slowness * np.sin(baz_rad + np.pi / 2)
    sy_perp = slowness * np.cos(baz_rad + np.pi / 2)
    delays_perp = np.zeros(n_elem, dtype=np.int64)
    for i in range(n_elem):
        delays_perp[i] = int(round((xs[i] * sx_perp + ys[i] * sy_perp) * sr))

    noise_sem = np.zeros(n_windows)
    for wi in range(n_windows):
        i0 = wi * step_samp
        i1 = i0 + win_samp
        if i1 > n_min:
            break
        sum_s = np.zeros(win_samp, dtype=np.float64)
        sum_q = 0.0
        for ei in range(n_elem):
            si = i0 - delays_perp[ei]
            ei_end = si + win_samp
            if si < 0 or ei_end > n_min:
                seg = np.zeros(win_samp)
            else:
                seg = data_list[ei][si:ei_end]
            sum_s += seg
            sum_q += float(np.sum(seg ** 2))
        noise_sem[wi] = float(np.sum(sum_s ** 2)) / (n_elem * sum_q) if sum_q > 0 else 0.0

    # Normalize: (signal_sem - noise_sem) / (1 - noise_sem)
    sem_raw = semblance[:n_windows]
    noise_floor = noise_sem[:n_windows]
    denom = np.maximum(1.0 - noise_floor, 0.01)
    sem_norm = (sem_raw - noise_floor) / denom
    sem_norm = np.clip(sem_norm, 0.0, 1.0)

    return time_centers[:n_windows], sem_norm


# ── Azimuthal power profile ─────────────────────────────────────────────────
def _azimuthal_power(power_grid, s_vals):
    """
    Collapse 2D FK power grid to 1D azimuthal power profile.

    Parameters
    ----------
    power_grid : 2D array (ny, nx) from _compute_fk result["power"]
    s_vals     : 1D array of slowness values from _compute_fk result["s_vals"]

    Returns
    -------
    (azimuths_deg, power_vs_azimuth) — 360 bins, 1° steps
    """
    ny, nx = power_grid.shape
    azimuths = np.arange(0, 360, 1.0)
    power_az = np.zeros(360, dtype=np.float64)

    cx = nx // 2
    cy = ny // 2
    r_max = len(s_vals) // 2

    for ai, az in enumerate(azimuths):
        az_rad = np.radians(az)
        sin_a = np.sin(az_rad)
        cos_a = np.cos(az_rad)
        max_pow = 0.0
        for ri in range(1, r_max):
            isx = cx + int(round(ri * sin_a))
            isy = cy + int(round(ri * cos_a))
            if 0 <= isx < nx and 0 <= isy < ny:
                val = power_grid[isy, isx]
                if val > max_pow:
                    max_pow = val
        power_az[ai] = max_pow

    return azimuths, power_az


# ── Cartesian conversion ───────────────────────────────────────────────────────
def _latlon_to_xyz(lats, lons, r=1.0):
    """Convert lat/lon degree arrays to Cartesian xyz on sphere of radius r."""
    lats_r = np.radians(np.asarray(lats, dtype=np.float64))
    lons_r = np.radians(np.asarray(lons, dtype=np.float64))
    x = r * np.cos(lats_r) * np.cos(lons_r)
    y = r * np.cos(lats_r) * np.sin(lons_r)
    z = r * np.sin(lats_r)
    return x, y, z
