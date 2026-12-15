# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/amplitude_dialog.py — Amplitude measurement dialog.

Called from picks.py right-click context menu → "Measure Amplitude…"
Only available for DB-backed picks (arid is not None).

ALL methods require response removal — amplitude in counts is meaningless.
Each method performs its own response removal to the output units it needs.

Seven measurement methods:
  Seismic:
    WA        — Wood-Anderson synthetic (ML)         → nm        amptype='AML'
    PGV       — Peak ground velocity                 → nm/s      amptype='PGV'
    DISP_PEAK — Displacement peak                    → nm        amptype='Ad'
    A5_2      — Half max peak-to-peak (IDC mb)       → nm        amptype='A5/2'
    MB_BB     — Broadband velocity peak (IASPEI mB)  → nm/s      amptype='Vmax'
  Infrasound:
    PRES_PEAK — Zero-to-peak overpressure            → Pa        amptype='Ap'
    RMS_PRES  — RMS pressure in window               → Pa        amptype='Arms'

Store raw amplitudes only — magnitude estimation is done separately in the
magnitude dialog, which consumes the stored A5/2 rows.
"""

import numpy as np
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QWidget, QDoubleSpinBox, QFrame,
)
from PySide6.QtGui import QFont
from PySide6.QtCore import Qt
from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..constants import dbg as _dbg
from ..dsp import _is_infrasound_channel


# ── Method catalogue ──────────────────────────────────────────────────────────

_SEISMIC_METHODS = [
    ('A5_2',      'A5/2 half peak-to-peak  (mb, IDC)'),
    ('ALG',       'Lg 3rd-largest swing  (mb(Lg), Nuttli)'),
    ('MB_BB',     'Broadband velocity peak  (mB, IASPEI)'),
    ('WA',        'Wood-Anderson peak  (ML)'),
    ('PGV',       'Peak ground velocity  (PGV, engineering)'),
    ('VPP',       'Peak-to-peak velocity  (max\u2212min)'),
    ('DISP_PEAK', 'Peak displacement  (mb / MS input)'),
]

_INFRA_METHODS = [
    ('PRES_PEAK', 'Pressure peak  (Pa)'),
    ('RMS_PRES',  'RMS pressure  (Pa)'),
]

# Hover help per method (shown as the method combo's tooltip)
_METHOD_TIPS = {
    'A5_2':      "Half the maximum peak-to-trough swing (nm) with its period,\n"
                 "measured on the IDC short-period filtered displacement trace.\n"
                 "Input for Veith-Clawson mb (amptype A5/2).",
    'ALG':       "Half the THIRD-largest adjacent peak-to-trough swing (nm)\n"
                 "with its period — Nuttli's 'sustained maximum' Lg amplitude\n"
                 "(ordered statistics over the whole window walk; amptype ALg).",
    'MB_BB':     "Peak broadband ground velocity Vmax (nm/s) over the P wavetrain\n"
                 "(no period needed).  Input for Gutenberg-Richter mB, IASPEI\n"
                 "convention: mB = log10(Vmax/2\u03c0) + Q(\u0394)  (amptype Vmax).",
    'WA':        "Peak displacement on a synthesized Wood-Anderson trace.\n"
                 "Input for local magnitude ML (Richter, 1935).",
    'PGV':       "Peak ground velocity (engineering / ShakeMap use).",
    'VPP':       "Maximum peak-to-peak ground velocity (nm/s) over the window\n"
                 "(max minus min), any phase (amptype Vpp).  FULL swing, not\n"
                 "half — for export to tools expecting peak-to-peak values.",
    'DISP_PEAK': "Zero-to-peak displacement (nm) with its period.\n"
                 "Generic mb / MS-style input on an unfiltered broadband trace.",
    'PRES_PEAK': "Zero-to-peak overpressure (Pa), sensitivity calibration only.",
    'RMS_PRES':  "Root-mean-square pressure (Pa) over the measurement window,\n"
                 "sensitivity calibration only.",
}

# Default window (seconds before/after pick) per method
_DEFAULT_WIN = {
    'A5_2':      (-0.5,   5.5),   # IDC measures max A/T in first ~5 s after P
    'ALG':       ( 0.0,  10.0),   # 10 s walk from the Lg onset (Nuttli)
    'MB_BB':     (-0.5,  30.0),   # IASPEI: whole P wavetrain, Vmax up to ~30 s
    'WA':        (-0.5,  30.0),
    'PGV':       (-0.5,   5.0),
    'VPP':       (-2.0,  18.0),   # ~2 s pre-onset noise + 18 s signal
    'DISP_PEAK': (-0.5,   5.0),
    'PRES_PEAK': (-0.1,  10.0),
    'RMS_PRES':  (-0.5,  10.0),
}

# ── Method configuration ──────────────────────────────────────────────────────

# Required response removal output per method
_REQUIRED_OUTPUT = {
    'A5_2':      'DISP',
    'ALG':       'DISP',
    'MB_BB':     'VEL',
    'WA':        'VEL',
    'PGV':       'VEL',
    'VPP':       'VEL',
    'DISP_PEAK': 'DISP',
    'DINT':      'VEL',
    'PRES_PEAK': 'VEL',   # infrasound: sensitivity-only path, not true VEL
    'RMS_PRES':  'VEL',
    'PIMP':      'VEL',
}

# Pre-filter corners (f1, f2, f3, f4) passed to remove_response().
# These stabilise the deconvolution at spectral edges — they are NOT
# a bandpass.  Fixed per method so the analyst's display filter has
# no effect on the measurement.
_METHOD_PREFILT = {
    'A5_2':      (0.200, 0.400,  8.0, 10.0),  # band set by 0.8–4.5 Hz postfilter
    'ALG':       (0.200, 0.400,  8.0, 10.0),  # band set by 0.5–5 Hz postfilter
    'MB_BB':     (0.010, 0.020,  8.0, 10.0),  # broad — pass periods out to 30 s
    'WA':        (0.005, 0.010, 45.0, 50.0),  # broad — WA response is the filter
    'PGV':       (0.050, 0.100, 25.0, 30.0),
    'VPP':       (0.500, 1.000, 120.0, 150.0),  # clamped to Nyquist at runtime
    'DISP_PEAK': (0.050, 0.100,  4.0,  5.0),
    'DINT':      (0.050, 0.100,  8.0, 10.0),
    'PRES_PEAK': (0.005, 0.010, 45.0, 50.0),  # broadband pressure
    'RMS_PRES':  (0.005, 0.010, 45.0, 50.0),
    'PIMP':      (0.005, 0.010, 45.0, 50.0),
}

# Post-removal zero-phase bandpass applied after deconvolution.
# None = broadband (no additional filter).
# These define the measurement passband independently of the display filter.
_METHOD_POSTFILTER = {
    'A5_2':      (0.80,  4.5),  # IDC SP measurement band
    'ALG':       (0.50,  5.0),  # Nuttli ~1 s Lg band (periods 0.2–2 s)
    'MB_BB':     (0.033, 5.0),  # IASPEI mB_BB band: periods 0.2–30 s
    'WA':        None,           # WA seismometer response is the filter
    'PGV':       (0.10, 20.0),  # broadband engineering PGV
    'VPP':       (2.00, 100.0), # wide SP band; capped at Nyquist at runtime
    'DISP_PEAK': (0.50,  2.5),  # mb P-wave passband (~1 s dominant period)
    'DINT':      (0.50,  5.0),  # explosion P-wave passband
    'PRES_PEAK': None,           # broadband pressure peak
    'RMS_PRES':  None,           # broadband RMS
    'PIMP':      None,           # broadband positive phase impulse
}


# ── JSON configuration (gwv/data/amplitudes.json) ─────────────────────────────
# Source of truth for measurement windows/filters, with per-station/channel
# overrides.  The dicts above are the built-in fallback when the file is
# missing or broken.  Validation is LOUD — bad entries are reported on the
# console and ignored, never silently applied.

import json as _json
import os as _os
from fnmatch import fnmatch as _fnmatch

AMP_CONFIG_PATH = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
    'data', 'amplitudes.json')

_amp_cfg_cache = [None]   # parsed config dict, or None until first load

_KNOWN_METHODS = set(_DEFAULT_WIN)
_RULE_KEYS = {'sta', 'chan', 'method', 'window', 'prefilt', 'postfilter'}
_PARAM_KEYS = {'window', 'prefilt', 'postfilter'}


def _valid_param(key, val):
    """True if a window/prefilt/postfilter value has the right shape."""
    if key == 'postfilter' and val is None:
        return True
    n = {'window': 2, 'prefilt': 4, 'postfilter': 2}[key]
    return (isinstance(val, (list, tuple)) and len(val) == n
            and all(isinstance(v, (int, float)) for v in val))


def _load_amp_config(force=False):
    """Parse amplitudes.json → {'auto': …, 'defaults': …, 'overrides': […]}.
    Falls back to the built-in dicts on any file-level failure."""
    if _amp_cfg_cache[0] is not None and not force:
        return _amp_cfg_cache[0]
    cfg = {'auto': {'min_snr': 0.0, 'existing': 'skip'},
           'defaults': {}, 'overrides': []}
    for m in _KNOWN_METHODS:
        cfg['defaults'][m] = {'window': tuple(_DEFAULT_WIN[m]),
                              'prefilt': tuple(_METHOD_PREFILT[m]),
                              'postfilter': _METHOD_POSTFILTER.get(m)}
    try:
        with open(AMP_CONFIG_PATH) as fh:
            raw = _json.load(fh)
    except FileNotFoundError:
        print(f'  [AMP] {AMP_CONFIG_PATH} not found — using built-in defaults')
        _amp_cfg_cache[0] = cfg
        return cfg
    except (OSError, _json.JSONDecodeError) as e:
        print(f'  [AMP] amplitudes.json unreadable ({e}) — '
              f'using built-in defaults')
        _amp_cfg_cache[0] = cfg
        return cfg

    auto = raw.get('auto', {})
    if not isinstance(auto, dict):
        print("  [AMP] amplitudes.json: 'auto' must be an object — ignored")
    else:
        try:
            cfg['auto']['min_snr'] = float(auto.get('min_snr', 0.0))
        except (TypeError, ValueError):
            print(f"  [AMP] amplitudes.json: bad auto.min_snr "
                  f"{auto.get('min_snr')!r} — using 0.0")
        ex = auto.get('existing', 'skip')
        if ex in ('skip', 'update'):
            cfg['auto']['existing'] = ex
        else:
            print(f"  [AMP] amplitudes.json: auto.existing must be 'skip' "
                  f"or 'update', got {ex!r} — using 'skip'")

    for m, d in (raw.get('defaults') or {}).items():
        if m not in _KNOWN_METHODS:
            print(f"  [AMP] amplitudes.json defaults: unknown method {m!r} "
                  f"— known: {sorted(_KNOWN_METHODS)}")
            continue
        if not isinstance(d, dict):
            print(f"  [AMP] amplitudes.json defaults.{m}: must be an object")
            continue
        for k, v in d.items():
            if k not in _PARAM_KEYS:
                print(f"  [AMP] amplitudes.json defaults.{m}: unknown key "
                      f"{k!r} — expected window/prefilt/postfilter")
            elif not _valid_param(k, v):
                print(f"  [AMP] amplitudes.json defaults.{m}.{k}: bad value "
                      f"{v!r} — ignored")
            else:
                cfg['defaults'][m][k] = (tuple(v) if v is not None else None)

    for i, rule in enumerate(raw.get('overrides') or []):
        if not isinstance(rule, dict):
            print(f'  [AMP] amplitudes.json override {i}: not an object '
                  f'— ignored')
            continue
        bad = False
        for k in rule:
            if k not in _RULE_KEYS:
                print(f'  [AMP] amplitudes.json override {i}: unknown key '
                      f'{k!r} — ignored rule')
                bad = True
        meth = rule.get('method', '*')
        if (not any(_fnmatch(m, meth) for m in _KNOWN_METHODS)):
            print(f'  [AMP] amplitudes.json override {i}: method {meth!r} '
                  f'matches nothing — known: {sorted(_KNOWN_METHODS)}')
            bad = True
        if not any(k in rule for k in _PARAM_KEYS):
            print(f'  [AMP] amplitudes.json override {i}: sets no '
                  f'window/prefilt/postfilter — ignored rule')
            bad = True
        for k in _PARAM_KEYS & set(rule):
            if not _valid_param(k, rule[k]):
                print(f'  [AMP] amplitudes.json override {i}.{k}: bad value '
                      f'{rule[k]!r} — ignored rule')
                bad = True
        if not bad:
            cfg['overrides'].append(rule)

    if cfg['overrides']:
        print(f"  [AMP] amplitudes.json: {len(cfg['overrides'])} override "
              f"rule(s) active")
    _amp_cfg_cache[0] = cfg
    return cfg


def amp_params(method, sta=None, chan=None):
    """Effective {'window', 'prefilt', 'postfilter'} for a method, after
    applying overrides matching this station/channel (case-insensitive
    globs, file order, later rules win)."""
    cfg = _load_amp_config()
    p = dict(cfg['defaults'].get(method) or
             {'window': _DEFAULT_WIN.get(method, (-0.5, 10.0)),
              'prefilt': _METHOD_PREFILT.get(
                  method, (0.005, 0.010, 45.0, 50.0)),
              'postfilter': _METHOD_POSTFILTER.get(method)})
    sta_u, chan_u = (sta or '').upper(), (chan or '').upper()
    for rule in cfg['overrides']:
        if not _fnmatch(method.upper(), rule.get('method', '*').upper()):
            continue
        if sta is not None and not _fnmatch(
                sta_u, rule.get('sta', '*').upper()):
            continue
        if chan is not None and not _fnmatch(
                chan_u, rule.get('chan', '*').upper()):
            continue
        for k in _PARAM_KEYS & set(rule):
            p[k] = tuple(rule[k]) if rule[k] is not None else None
    return p


def amp_auto_config():
    """AutoAmp batch settings: {'min_snr': float, 'existing': 'skip'|'update'}."""
    return dict(_load_amp_config()['auto'])


# ── Helpers ───────────────────────────────────────────────────────────────────

def _measure_period(data: np.ndarray, sampling_rate: float,
                    peak_idx: int) -> float:
    """
    Estimate dominant period from zero-crossing bracket around the peak.
    Returns period in seconds, or -1.0 if it cannot be determined.
    """
    if len(data) < 4:
        return -1.0
    zc_before = None
    for i in range(peak_idx - 1, 0, -1):
        if data[i] * data[i - 1] <= 0:
            zc_before = i - 0.5
            break
    zc_after = None
    for i in range(peak_idx, len(data) - 1):
        if data[i] * data[i + 1] <= 0:
            zc_after = i + 0.5
            break
    if zc_before is not None and zc_after is not None:
        return float(2.0 * (zc_after - zc_before) / sampling_rate)
    return -1.0


def _compute_snr(data: np.ndarray, t_arr: np.ndarray,
                 t_sig_start: float, t_sig_end: float,
                 t_noise_dur: float = 30.0) -> float:
    """
    RMS(signal window) / RMS(noise window before signal).
    Returns -1.0 if either window is too short.
    """
    noise_mask = (t_arr >= t_sig_start - t_noise_dur) & (t_arr < t_sig_start)
    sig_mask   = (t_arr >= t_sig_start) & (t_arr <= t_sig_end)
    if noise_mask.sum() < 8 or sig_mask.sum() < 4:
        return -1.0
    rms_noise = float(np.sqrt(np.mean(data[noise_mask] ** 2)))
    if rms_noise <= 0.0:
        return -1.0
    return float(np.sqrt(np.mean(data[sig_mask] ** 2))) / rms_noise


def _remove_response(tr, inv, method: str, postfilt='default') -> tuple:
    """
    Copy a trace, remove instrument response, apply method-specific filters.
    Returns (t_arr, data, sampling_rate).
    Raises RuntimeError on failure.

    postfilt: 'default' uses _METHOD_POSTFILTER[method]; None skips the
    post-removal bandpass (broadband output); an (flo, fhi) tuple overrides
    the method band.

    For infrasound channels (SEED channel char[1] == 'D'):
        Sensitivity-only correction (counts → Pa).  Pre/post filters
        are not applied — the impulse response of a pressure sensor
        is not a velocity response and full deconvolution is wrong.
    For seismic channels:
        Full poles/zeros deconvolution using _METHOD_PREFILT corners,
        followed by the zero-phase bandpass in _METHOD_POSTFILTER.
    """
    tf = tr.copy()

    # Restore raw counts — measurement must start from unfiltered data.
    from ..dsp import _raw_trace_data, slot_id
    raw = _raw_trace_data.get(slot_id(tr))
    if raw is not None and len(raw) == len(tf.data):
        tf.data = raw.copy()

    sr   = tf.stats.sampling_rate
    nyq  = sr / 2.0
    chan = tf.stats.channel

    # ── Infrasound: sensitivity-only correction → Pa ──────────────────────
    if len(chan) >= 2 and chan[1].upper() == 'D':
        try:
            resp = inv.get_response(tf.id, tf.stats.starttime)
            sens = resp.instrument_sensitivity.value
            if not sens or sens == 0.0:
                raise ValueError('overall sensitivity is zero or missing')
            tf.data = tf.data.astype(np.float64) / sens
        except Exception as e:
            raise RuntimeError(f'Infrasound sensitivity correction failed: {e}')
        t_arr = tf.times('timestamp').astype(np.float64)
        return t_arr, tf.data, sr

    # ── Seismic: full poles/zeros deconvolution ───────────────────────────
    # Windows/filters come from amplitudes.json (per-station overrides
    # included); the module dicts are the built-in fallback.
    _params  = amp_params(method, tf.stats.station, tf.stats.channel)
    output   = _REQUIRED_OUTPUT.get(method, 'VEL')
    pre_filt = _params['prefilt']

    # Clamp f3/f4 to Nyquist
    f1, f2, f3, f4 = pre_filt
    f3 = min(f3, nyq * 0.80)
    f4 = min(f4, nyq * 0.90)

    # Match inventory location code — SAC files often carry empty/wrong loc
    sel = inv.select(network=tf.stats.network, station=tf.stats.station,
                     location=tf.stats.location, channel=tf.stats.channel)
    if not (sel.networks and sel.networks[0].stations
            and sel.networks[0].stations[0].channels):
        sel2 = inv.select(network=tf.stats.network, station=tf.stats.station,
                          channel=tf.stats.channel)
        if (sel2.networks and sel2.networks[0].stations
                and sel2.networks[0].stations[0].channels):
            tf.stats.location = (
                sel2.networks[0].stations[0].channels[0].location_code)

    try:
        tf.remove_response(inventory=inv, pre_filt=(f1, f2, f3, f4),
                           output=output, water_level=60)
    except Exception as e:
        raise RuntimeError(f'Response removal failed: {e}')

    # ── Post-removal bandpass (method-specific, zero-phase) ───────────────
    if postfilt == 'default':
        postfilt = _params['postfilter']
    if postfilt is not None:
        flo, fhi = postfilt
        flo = max(flo, f1)           # never ask for lower than pre-filter floor
        fhi = min(fhi, nyq * 0.90)  # never exceed Nyquist
        if flo < fhi:
            from scipy.signal import butter, sosfiltfilt
            sos = butter(4, [flo / nyq, fhi / nyq],
                         btype='band', output='sos')
            tf.data = sosfiltfilt(sos, tf.data)

    t_arr = tf.times('timestamp').astype(np.float64)
    return t_arr, tf.data.astype(np.float64), sr

# ── Measurement functions ─────────────────────────────────────────────────────
# Every method requires an inventory and performs its own response removal
# to the exact output units it needs.

def _meas_wa(tr, inv, t_start, t_end) -> dict:
    """
    Wood-Anderson synthetic amplitude (ML standard).
    Response removal → VEL → WA simulation → peak displacement in nm.
    """
    from obspy.signal.invsim import simulate_seismometer

    # Trim with pre-filter buffer
    t_buf = max(t_start - 60.0, float(tr.stats.starttime))
    tf = tr.copy()
    from ..dsp import _raw_trace_data, slot_id
    raw = _raw_trace_data.get(slot_id(tr))
    if raw is not None and len(raw) == len(tf.data):
        tf.data = raw.copy()

    try:
        tf.trim(starttime=UTCDateTime(t_buf), endtime=UTCDateTime(t_end + 5.0))
    except Exception as e:
        return {'error': f'Trim failed: {e}'}

    sr  = tf.stats.sampling_rate
    nyq = sr / 2.0
    f1, f2, f3, f4 = _METHOD_PREFILT['WA']   # (0.005, 0.010, 45.0, 50.0)
    f3 = min(f3, nyq * 0.80)
    f4 = min(f4, nyq * 0.90)

    # Match inventory location code
    sel = inv.select(network=tf.stats.network, station=tf.stats.station,
                     location=tf.stats.location, channel=tf.stats.channel)
    if not (sel.networks and sel.networks[0].stations
            and sel.networks[0].stations[0].channels):
        sel2 = inv.select(network=tf.stats.network, station=tf.stats.station,
                          channel=tf.stats.channel)
        if (sel2.networks and sel2.networks[0].stations
                and sel2.networks[0].stations[0].channels):
            tf.stats.location = sel2.networks[0].stations[0].channels[0].location_code

    try:
        tf.remove_response(inventory=inv, pre_filt=(f1, f2, f3, f4),
                           output='VEL', water_level=60)
    except Exception as e:
        return {'error': f'Response removal failed: {e}'}

    # WA simulation (input: m/s  output: m on WA pendulum).
    # ONE zero, not two: the classic WA PAZ (two zeros) is written for
    # DISPLACEMENT input — with velocity input the s in V = sD eats one
    # zero.  Two zeros on VEL gave the derivative of the WA trace —
    # amplitudes scaled by 2*pi*f: too HIGH above ~0.16 Hz, too LOW
    # below (~0.8-1.8 ML units at 1-10 Hz).  Matches ObsPy's ML example.
    paz_wa = {
        'poles':       [-5.49779 + 5.60886j, -5.49779 - 5.60886j],
        'zeros':       [0j],
        'gain':        2080.0,        # WA static magnification (Uhrhammer & Collins, 1990)
        'sensitivity': 1.0,
    }
    try:
        wa = simulate_seismometer(
            tf.data, sr, paz_remove=None,
            paz_simulate=paz_wa, water_level=60)
    except Exception as e:
        return {'error': f'WA simulation failed: {e}'}

    wa_nm = wa * 1e9   # m → nm
    t_arr = tf.times('timestamp').astype(np.float64)

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Measurement window contains < 4 samples.'}

    wa_win = wa_nm[mask]
    t_win  = t_arr[mask]

    peak_idx = int(np.argmax(np.abs(wa_win)))
    amp      = float(np.abs(wa_win[peak_idx]))
    amptime  = float(t_win[peak_idx])
    per      = _measure_period(wa_win, sr, peak_idx)
    snr      = _compute_snr(wa_nm, t_arr, t_start, t_end)

    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'nm', 'amptype': 'AML',
            '_plot_t': t_arr, '_plot_d': wa_nm,
            '_marks': [(amptime, float(wa_win[peak_idx]))],
            'label': f'{amp:.3g} nm  (per={per:.3g} s)' if per > 0
                     else f'{amp:.3g} nm'}


def _meas_vel_peak(tr, inv, t_start, t_end) -> dict:
    """
    Peak ground velocity (PGV, engineering seismology).
    Response removal → VEL (m/s) → convert to nm/s.
    """
    t_arr, data, sr = _remove_response(tr, inv, 'PGV')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    data_nm = data * 1e9   # m/s → nm/s
    seg = data_nm[mask]
    t_w = t_arr[mask]

    peak_idx = int(np.argmax(np.abs(seg)))
    amp      = float(np.abs(seg[peak_idx]))
    amptime  = float(t_w[peak_idx])
    per      = _measure_period(seg, sr, peak_idx)
    snr      = _compute_snr(data_nm, t_arr, t_start, t_end)

    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'nm/s', 'amptype': 'PGV',
            '_plot_t': t_arr, '_plot_d': data_nm,
            '_marks': [(amptime, float(seg[peak_idx]))],
            'label': f'{amp:.3g} nm/s  (per={per:.3g} s)' if per > 0
                     else f'{amp:.3g} nm/s'}


def _meas_vpp(tr, inv, t_start, t_end) -> dict:
    """
    Maximum peak-to-peak ground velocity.
    Response removal → VEL (m/s) → zero-phase 2–100 Hz bandpass (capped
    at Nyquist) → Vpp = max − min over the window, in nm/s.  Any phase.
    Stored FULL swing (not halved) — unlike the A5/2 family's
    half-swing convention — for export to tools expecting true
    peak-to-peak values.
    """
    t_arr, data, sr = _remove_response(tr, inv, 'VPP')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    data_nm = data * 1e9   # m/s → nm/s
    seg = data_nm[mask]
    t_w = t_arr[mask]

    i_max = int(np.argmax(seg))
    i_min = int(np.argmin(seg))
    amp     = float(seg[i_max] - seg[i_min])       # full peak-to-peak
    amptime = float(t_w[max(i_max, i_min)])        # later of the two extremes
    snr     = _compute_snr(data_nm, t_arr, t_start, t_end)

    return {'amp': amp, 'per': -1.0, 'amptime': amptime, 'snr': snr,
            'units': 'nm/s', 'amptype': 'Vpp',
            '_plot_t': t_arr, '_plot_d': data_nm,
            '_marks': [(float(t_w[i_max]), float(seg[i_max])),
                       (float(t_w[i_min]), float(seg[i_min]))],
            'label': f'{amp:.3g} nm/s  (peak-to-peak)'}


def _meas_mb_bb(tr, inv, t_start, t_end) -> dict:
    """
    Broadband body-wave velocity peak (IASPEI mB_BB convention).
    Response removal → VEL (m/s) → zero-phase 0.033–5 Hz bandpass
    (periods 0.2–30 s) → Vmax = peak |velocity| in nm/s.
    Station mB = log10(Vmax / 2π) + Q(Δ, h)   [Gutenberg & Richter, 1956;
    Bormann & Saul, 2008] — Vmax/2π ≡ (A/T) at the time of maximum velocity.
    """
    t_arr, data, sr = _remove_response(tr, inv, 'MB_BB')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    data_nm = data * 1e9   # m/s → nm/s
    seg = data_nm[mask]
    t_w = t_arr[mask]

    peak_idx = int(np.argmax(np.abs(seg)))
    amp      = float(np.abs(seg[peak_idx]))
    amptime  = float(t_w[peak_idx])
    per      = _measure_period(seg, sr, peak_idx)
    snr      = _compute_snr(data_nm, t_arr, t_start, t_end)

    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'nm/s', 'amptype': 'Vmax',
            '_plot_t': t_arr, '_plot_d': data_nm,
            '_marks': [(amptime, float(seg[peak_idx]))],
            'label': f'{amp:.3g} nm/s  (per={per:.3g} s)' if per > 0
                     else f'{amp:.3g} nm/s'}


def _meas_disp_peak(tr, inv, t_start, t_end) -> dict:
    """
    Peak displacement amplitude.
    Response removal → DISP (m) → convert to nm.
    """
    t_arr, data, sr = _remove_response(tr, inv, 'DISP_PEAK')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    data_nm = data * 1e9   # m → nm
    seg = data_nm[mask]
    t_w = t_arr[mask]

    peak_idx = int(np.argmax(np.abs(seg)))
    amp      = float(np.abs(seg[peak_idx]))
    amptime  = float(t_w[peak_idx])
    per      = _measure_period(seg, sr, peak_idx)
    snr      = _compute_snr(data_nm, t_arr, t_start, t_end)

    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'nm', 'amptype': 'Ad',
            '_plot_t': t_arr, '_plot_d': data_nm,
            '_marks': [(amptime, float(seg[peak_idx]))],
            'label': f'{amp:.3g} nm  (per={per:.3g} s)' if per > 0
                     else f'{amp:.3g} nm'}


def _a5_2_measure(t_arr, data_m, sr, t_start, t_end, band=None,
                  rank=1, method='A5_2', amptype='A5/2') -> dict:
    """
    Core swing pick on a broadband displacement trace (metres).
    Applies the zero-phase *band* bandpass (default = the method's
    measurement band in _METHOD_POSTFILTER), walks all adjacent
    peak-to-trough swings in the window, order-sorts them, picks the
    *rank*-th largest (rank=1 → IDC A5/2 max swing; rank=3 → Nuttli's
    'sustained maximum' Lg amplitude), and corrects for the filter gain
    at the measured period.  Separated from _meas_a5_2 so callers
    holding a cached broadband trace (e.g. the magnitude dialog's live
    band re-measurement) can re-filter cheaply without repeating the
    response removal.
    """
    flo0, fhi0 = band if band is not None else _METHOD_POSTFILTER[method]
    nyq = sr / 2.0
    # Same clamps as _remove_response: never below the deconvolution
    # pre-filter floor, never above Nyquist.
    flo = max(float(flo0), _METHOD_PREFILT[method][0])
    fhi = min(float(fhi0), nyq * 0.90)
    if flo >= fhi:
        return {'error': f'Invalid band {flo0:g}-{fhi0:g} Hz.'}
    from scipy.signal import butter, sosfiltfilt, sosfreqz
    sos = butter(4, [flo / nyq, fhi / nyq], btype='band', output='sos')
    data = sosfiltfilt(sos, data_m)

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    data_nm = data * 1e9   # m → nm
    seg = data_nm[mask]
    t_w = t_arr[mask]

    # Local extrema: sign change of the first difference.  Include the
    # window endpoints so an edge half-swing is still a candidate.
    d = np.diff(seg)
    ext = np.where(np.sign(d[1:]) * np.sign(d[:-1]) < 0)[0] + 1
    ext = np.concatenate(([0], ext, [len(seg) - 1]))
    ext = np.unique(ext)
    if len(ext) < 2:
        return {'error': 'No peak-to-trough swing found in window.'}

    swings = np.abs(np.diff(seg[ext]))
    # Ordered statistics: rank=1 → largest swing, rank=3 → third largest.
    if len(swings) < rank:
        return {'error': f'Only {len(swings)} swing(s) in window — '
                         f'need ≥ {rank} for this measurement.'}
    k  = int(np.argsort(swings)[-rank])
    i0, i1 = int(ext[k]), int(ext[k + 1])

    amp     = float(swings[k] / 2.0)
    per     = float(2.0 * (t_w[i1] - t_w[i0]))
    amptime = float(t_w[i0])
    snr     = _compute_snr(data_nm, t_arr, t_start, t_end)

    # Correct for the measurement filter's gain at the measured period.
    # sosfiltfilt squares the order-4 Butterworth response, so near/below
    # the low corner the filtered swing underestimates true ground
    # displacement (e.g. gain 0.23 at 1.4 s for 0.8 Hz).  Dividing by the
    # gain makes the stored nm value true ground motion, per IDC practice.
    gain = 1.0
    if per > 0:
        _, h = sosfreqz(sos, worN=[1.0 / per], fs=sr)
        gain = float(abs(h[0]) ** 2)
    if gain < 0.10:
        return {'error': f'Period {per:.2f} s is outside the '
                         f'{flo:g}-{fhi:g} Hz measurement band '
                         f'(filter gain {gain:.2f}) - '
                         f'amplitude not recoverable.'}
    if gain < 0.999:
        amp /= gain

    _flt = f'  filt x{1.0/gain:.2f}' if gain < 0.999 else ''
    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'nm', 'amptype': amptype,
            '_plot_t': t_arr, '_plot_d': data_nm,
            '_marks': [(float(t_w[i0]), float(seg[i0])),
                       (float(t_w[i1]), float(seg[i1]))],
            'label': f'{amp:.3g} nm  (per={per:.3g} s){_flt}' if per > 0
                     else f'{amp:.3g} nm'}


def _meas_a5_2(tr, inv, t_start, t_end, band=None) -> dict:
    """
    A5/2 — half of the maximum adjacent peak-to-trough swing (IDC mb).
    Response removal → DISP → zero-phase bandpass (default 0.8–4.5 Hz,
    override via *band*) → nm.
    amp = max |peak − trough| / 2      (adjacent extrema only)
    per = 2 × (trough time − peak time)   (the swing is a half cycle)
    Station mb = log10(amp/per) + VC(Δ, h)   [Veith & Clawson, 1972]
    """
    t_arr, data, sr = _remove_response(tr, inv, 'A5_2', postfilt=None)
    return _a5_2_measure(t_arr, data, sr, t_start, t_end, band)


def _meas_alg(tr, inv, t_start, t_end, band=None) -> dict:
    """
    ALg — half of the THIRD-largest adjacent peak-to-trough swing
    (Nuttli, 1973 'sustained maximum' Lg amplitude, ordered statistics).
    Response removal → DISP → zero-phase bandpass (default 0.5–5 Hz,
    override via *band*) → nm.  Same walk as A5/2, but the swings are
    order-sorted and the third largest is returned, so one freak cycle
    cannot set the measurement.
    """
    t_arr, data, sr = _remove_response(tr, inv, 'ALG', postfilt=None)
    return _a5_2_measure(t_arr, data, sr, t_start, t_end, band,
                         rank=3, method='ALG', amptype='ALg')


def _meas_pres_peak(tr, inv, t_start, t_end) -> dict:
    """
    Zero-to-peak overpressure in Pa.
    Response removal → VEL (sensitivity correction for infrasound → Pa).
    """
    t_arr, data, sr = _remove_response(tr, inv, 'PRES_PEAK')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    seg = data[mask]
    t_w = t_arr[mask]

    peak_idx = int(np.argmax(np.abs(seg)))
    amp      = float(np.abs(seg[peak_idx]))
    amptime  = float(t_w[peak_idx])
    per      = _measure_period(seg, sr, peak_idx)
    snr      = _compute_snr(data, t_arr, t_start, t_end)

    return {'amp': amp, 'per': per, 'amptime': amptime, 'snr': snr,
            'units': 'Pa', 'amptype': 'Ap',
            '_plot_t': t_arr, '_plot_d': data,
            '_marks': [(amptime, float(seg[peak_idx]))],
            'label': f'{amp:.3g} Pa  (per={per:.3g} s)' if per > 0
                     else f'{amp:.3g} Pa'}


def _meas_rms_pres(tr, inv, t_start, t_end) -> dict:
    """
    RMS pressure over the measurement window in Pa.
    Response removal → VEL (sensitivity correction for infrasound → Pa).
    """
    t_arr, data, sr = _remove_response(tr, inv, 'RMS_PRES')

    mask = (t_arr >= t_start) & (t_arr <= t_end)
    if mask.sum() < 4:
        return {'error': 'Window too short.'}

    seg = data[mask]
    t_w = t_arr[mask]

    amp     = float(np.sqrt(np.mean(seg ** 2)))
    amptime = float(t_w[len(t_w) // 2])   # midpoint of window

    return {'amp': amp, 'per': float(t_end - t_start), 'amptime': amptime,
            'snr': _compute_snr(data, t_arr, t_start, t_end),
            'units': 'Pa', 'amptype': 'Arms',
            '_plot_t': t_arr, '_plot_d': data,
            '_marks': [],
            'label': f'{amp:.3g} Pa  (RMS)'}



# ── Main dialog ───────────────────────────────────────────────────────────────

def amplitude_dialog(pick: dict):
    """
    Open the amplitude measurement dialog for a DB-backed pick.
    pick must have arid, sta, chan, time, phase keys.
    """
    pw = _st.state.get('canvas')
    parent = pw.window() if pw is not None else None

    arid = pick.get('arid')
    if arid is None:
        return   # shouldn't be called for non-DB picks

    sta   = pick.get('sta', '?')
    chan  = pick.get('chan', '?')
    phase = pick.get('phase', '?')
    t_pick = float(pick.get('time', 0.0))

    is_infra = _is_infrasound_channel(chan)
    methods  = _INFRA_METHODS if is_infra else _SEISMIC_METHODS

    # Find the matching trace
    from ..dsp import slot_id as _slot_id
    slot   = pick.get('slot_id')
    tr     = None
    for candidate in _st.state.get('unique_traces', []):
        if slot is not None and _slot_id(candidate) == slot:
            tr = candidate
            break
        if tr is None and candidate.stats.station == sta:
            tr = candidate   # fallback
    if tr is None:
        print(f'  amplitude_dialog: no trace found for {sta}.{chan}')
        return

    # Check inventory up front
    inv = _st._inventory[0]
    if inv is None:
        from ..plot.canvas import set_status
        set_status('Amplitude measurement requires an inventory (response removal).')
        return

    # ── Build dialog ──────────────────────────────────────────────────────────
    dlg = QDialog(parent)
    dlg.setWindowTitle(f'Amplitude Measurement  ·  {sta}.{chan}')
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    dlg.resize(460, 560)
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")

    mono  = QFont('Arial', 12)
    bold  = QFont('Arial', 12, QFont.Weight.Bold)
    small = QFont('Arial', 11)

    def _lbl(text, font=mono, color=None):
        w = QLabel(text); w.setFont(font)
        w.setStyleSheet(f"color:{color or theme.get('FG_DIM')}; "
                        f"background:{theme.get('BG_PANEL')};")
        return w

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(10, 10, 10, 10)
    outer.setSpacing(6)

    # Header
    try:
        t_str = str(UTCDateTime(t_pick))[:19]
    except Exception:
        t_str = str(t_pick)
    outer.addWidget(_lbl(
        f'{phase}  ·  {sta}.{chan}  ·  {t_str}  ·  ARID:{arid}',
        font=bold, color=theme.get('FG_TEXT')))

    # Separator
    sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color:{theme.get('BORDER')};")
    outer.addWidget(sep)

    # Method selector
    meth_w = QWidget()
    meth_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    meth_l = QHBoxLayout(meth_w)
    meth_l.setContentsMargins(0, 0, 0, 0); meth_l.setSpacing(6)
    meth_l.addWidget(_lbl('Method:'))
    method_cb = QComboBox()
    method_cb.setFont(mono)
    _in_bg = theme.get('BG_INPUT')
    _in_fg = theme.fg_for(_in_bg)
    method_cb.setStyleSheet(
        f'QComboBox{{background:{_in_bg};color:{_in_fg};border:none;padding:2px 6px;}}'
        f'QComboBox QAbstractItemView{{background:{_in_bg};color:{_in_fg};'
        f"selection-background-color:{theme.get('ACCENT')};}}")
    for key, label in methods:
        method_cb.addItem(label, userData=key)
    meth_l.addWidget(method_cb, stretch=1)
    outer.addWidget(meth_w)

    # Window controls
    win_w = QWidget()
    win_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    win_l = QHBoxLayout(win_w)
    win_l.setContentsMargins(0, 0, 0, 0); win_l.setSpacing(6)
    win_l.addWidget(_lbl('Window:'))
    spin_before = QDoubleSpinBox()
    spin_after  = QDoubleSpinBox()
    for sp in (spin_before, spin_after):
        sp.setRange(-300.0, 600.0); sp.setSingleStep(0.5); sp.setDecimals(1)
        sp.setStyleSheet(
            f'QDoubleSpinBox{{background:{_in_bg};color:{_in_fg};border:none;padding:2px;}}')
        sp.setFont(small); sp.setFixedWidth(72)
    spin_before.setValue(-0.5)
    spin_after.setValue(30.0)
    spin_before.setToolTip(
        "Window start in seconds relative to the pick (negative = before).\n"
        "Defaults follow the selected method's convention, tunable per\n"
        "method and per station/channel in gwv/data/amplitudes.json.")
    spin_after.setToolTip(
        "Window end in seconds after the pick.\n"
        "Defaults follow the selected method's convention, tunable per\n"
        "method and per station/channel in gwv/data/amplitudes.json.")
    win_l.addWidget(spin_before)
    win_l.addWidget(_lbl('to'))
    win_l.addWidget(spin_after)
    win_l.addWidget(_lbl('s from pick'))
    win_l.addStretch()
    outer.addWidget(win_w)

    # Results area
    sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
    sep2.setStyleSheet(f"color:{theme.get('BORDER')};"); outer.addWidget(sep2)

    res_lbl = QLabel('Click  Compute  to measure.')
    res_lbl.setFont(mono)
    res_lbl.setStyleSheet(
        f"color:{theme.get('FG_DIM')}; background:{theme.get('BG_PANEL')}; "
        f"padding:4px 0px;")
    res_lbl.setWordWrap(True)
    outer.addWidget(res_lbl)

    amp_lbl = QLabel('')
    amp_lbl.setFont(QFont('Arial', 14, QFont.Weight.Bold))
    amp_lbl.setStyleSheet(
        f"color:{theme.get('FG_TEXT')}; background:{theme.get('BG_PANEL')}; "
        f"padding:2px 0px;")
    outer.addWidget(amp_lbl)

    # ── Measurement preview plot ──────────────────────────────────────────────
    # Shows the processed (response-removed, method-filtered) trace around
    # the measurement window, with the window shaded and the measured
    # peak/swing marked.
    import pyqtgraph as pg
    prev_pw = pg.PlotWidget()
    prev_pw.setBackground(theme.get('BG_PANEL'))
    prev_pw.setMinimumHeight(160)
    prev_pw.setMouseEnabled(x=True, y=True)
    prev_pw.showGrid(x=True, y=True, alpha=0.15)
    prev_pw.getPlotItem().getAxis('bottom').setLabel('s from pick')
    prev_pw.hide()
    outer.addWidget(prev_pw, stretch=1)

    def _update_preview(r):
        prev_pw.clear()
        t = r.get('_plot_t');  d = r.get('_plot_d')
        if t is None or d is None or len(t) < 2:
            prev_pw.hide()
            return
        t_start = r['_t_start'];  t_end = r['_t_end']
        dur = max(t_end - t_start, 1e-3)
        m = (t >= t_start - 0.5 * dur) & (t <= t_end + 0.5 * dur)
        if m.sum() < 2:
            prev_pw.hide()
            return
        tp = t[m] - t_pick          # x axis: seconds from pick
        dp = d[m]
        # Shaded measurement window
        reg = pg.LinearRegionItem(
            values=(t_start - t_pick, t_end - t_pick), movable=False,
            brush=pg.mkBrush(theme.get('ACCENT') + '30'))
        reg.setZValue(-10)
        for _ln in reg.lines:
            _ln.setPen(pg.mkPen(theme.get('ACCENT'), width=0.8))
        prev_pw.addItem(reg)
        prev_pw.plot(tp, dp, pen=pg.mkPen(theme.get('FG_TEXT'), width=1.0))
        marks = r.get('_marks') or []
        if marks:
            mx = [mt - t_pick for mt, _ in marks]
            my = [mv for _, mv in marks]
            if len(marks) == 2:   # A5/2 swing: connect peak → trough
                prev_pw.plot(mx, my, pen=pg.mkPen(
                    theme.get('DANGER'), width=1.2,
                    style=Qt.PenStyle.DashLine))
            prev_pw.addItem(pg.ScatterPlotItem(
                mx, my, size=8, symbol='o',
                pen=pg.mkPen(theme.get('DANGER'), width=1.2),
                brush=pg.mkBrush(0, 0, 0, 0)))
        elif r.get('amptype') == 'Arms':   # RMS: show ±amp level lines
            for s in (1.0, -1.0):
                prev_pw.addItem(pg.InfiniteLine(
                    pos=s * r['amp'], angle=0,
                    pen=pg.mkPen(theme.get('DANGER'), width=0.8,
                                 style=Qt.PenStyle.DashLine)))
        prev_pw.getPlotItem().getAxis('left').setLabel(r.get('units', ''))
        prev_pw.autoRange()
        prev_pw.show()

    outer.addStretch()

    # Buttons
    sep3 = QFrame(); sep3.setFrameShape(QFrame.Shape.HLine)
    sep3.setStyleSheet(f"color:{theme.get('BORDER')};"); outer.addWidget(sep3)
    btn_w = QWidget()
    btn_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
    btn_l = QHBoxLayout(btn_w)
    btn_l.setContentsMargins(0, 0, 0, 0); btn_l.setSpacing(6)

    compute_btn = QPushButton('Compute')
    compute_btn.setToolTip(
        "Remove the instrument response to the method's required output,\n"
        "apply the method's filter, and measure within the window.\n"
        "Nothing is saved until you click Accept.")
    compute_btn.setFont(bold)
    _acc_bg = theme.get('ACCENT')
    compute_btn.setStyleSheet(
        f'background:{_acc_bg}; color:{theme.fg_for(_acc_bg)}; '
        f'border:none; padding:5px 14px;')

    accept_btn = QPushButton('Accept')
    accept_btn.setToolTip(
        "Write the measurement to the amplitude table, linked to this\n"
        "arrival (ARID).  If the same amplitude type already exists you\n"
        "can update it in place or add a new row.")
    accept_btn.setFont(bold)
    _ok_bg = theme.get('SUCCESS')
    accept_btn.setStyleSheet(
        f'background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; '
        f'border:none; padding:5px 14px;')
    accept_btn.setEnabled(False)

    cancel_btn = QPushButton('Cancel')
    cancel_btn.setFont(mono)
    cancel_btn.setStyleSheet(
        f'background:{_in_bg}; color:{_in_fg}; border:none; padding:5px 14px;')

    btn_l.addWidget(compute_btn)
    btn_l.addWidget(accept_btn)
    btn_l.addStretch()
    btn_l.addWidget(cancel_btn)
    outer.addWidget(btn_w)

    cancel_btn.clicked.connect(dlg.reject)

    # ── State ──────────────────────────────────────────────────────────────────
    _result = [None]   # holds last successful measurement dict

    # ── Update window spinboxes when method changes ───────────────────────────
    def _on_method_changed():
        key = method_cb.currentData()
        lo, hi = amp_params(key, sta, chan)['window']
        method_cb.setToolTip(_METHOD_TIPS.get(key, ''))
        spin_before.setValue(lo)
        spin_after.setValue(hi)
        _result[0] = None
        accept_btn.setEnabled(False)
        res_lbl.setText('Click  Compute  to measure.')
        amp_lbl.setText('')
        prev_pw.clear()
        prev_pw.hide()

    method_cb.currentIndexChanged.connect(_on_method_changed)
    _on_method_changed()   # init defaults

    # ── Compute ───────────────────────────────────────────────────────────────
    def _compute():
        _result[0] = None
        accept_btn.setEnabled(False)
        amp_lbl.setText('')
        prev_pw.clear()
        prev_pw.hide()

        key       = method_cb.currentData()
        win_lo    = spin_before.value()
        win_hi    = spin_after.value()
        t_start   = t_pick + win_lo
        t_end     = t_pick + win_hi

        try:
            if key == 'A5_2':
                r = _meas_a5_2(tr, inv, t_start, t_end)
            elif key == 'ALG':
                r = _meas_alg(tr, inv, t_start, t_end)
            elif key == 'MB_BB':
                r = _meas_mb_bb(tr, inv, t_start, t_end)
            elif key == 'WA':
                r = _meas_wa(tr, inv, t_start, t_end)
            elif key == 'PGV':
                r = _meas_vel_peak(tr, inv, t_start, t_end)
            elif key == 'VPP':
                r = _meas_vpp(tr, inv, t_start, t_end)
            elif key == 'DISP_PEAK':
                r = _meas_disp_peak(tr, inv, t_start, t_end)
            elif key == 'PRES_PEAK':
                r = _meas_pres_peak(tr, inv, t_start, t_end)
            elif key == 'RMS_PRES':
                r = _meas_rms_pres(tr, inv, t_start, t_end)
            else:
                r = {'error': f'Unknown method: {key}'}

        except Exception as exc:
            r = {'error': str(exc)}

        if 'error' in r:
            res_lbl.setText(f'Error: {r["error"]}')
            res_lbl.setStyleSheet(
                f"color:{theme.get('DANGER')}; "
                f"background:{theme.get('BG_PANEL')}; padding:4px 0px;")
            return

        _result[0] = r
        _result[0]['_t_start'] = t_start
        _result[0]['_t_end']   = t_end

        # Build result text
        snr_str = f'{r["snr"]:.1f}' if r.get('snr', -1) > 0 else '—'
        per_str = f'{r["per"]:.3g} s' if r.get('per', -1) > 0 else '—'
        try:
            at_str = str(UTCDateTime(r['amptime']))[:23]
        except Exception:
            at_str = str(r.get('amptime', ''))

        detail = (f'Period / duration:  {per_str}\n'
                  f'SNR:                {snr_str}\n'
                  f'Amp time:           {at_str}\n'
                  f'Type / units:       {r["amptype"]}  [{r["units"]}]')
        res_lbl.setText(detail)
        res_lbl.setStyleSheet(
            f"color:{theme.get('FG_DIM')}; "
            f"background:{theme.get('BG_PANEL')}; padding:4px 0px;")
        amp_lbl.setText(r.get('label', f'{r["amp"]:.4g} {r["units"]}'))
        try:
            _update_preview(r)
        except Exception as e:
            _dbg(1, f'amplitude_dialog preview swallowed: {e}')
        accept_btn.setEnabled(True)

    compute_btn.clicked.connect(_compute)

    # ── Accept ────────────────────────────────────────────────────────────────
    def _accept():
        r = _result[0]
        if r is None:
            return
        db = _st._db[0]
        if db is None:
            res_lbl.setText('No database open.')
            return
        try:
            # Re-measurement check: same arid + amptype already stored?
            # Offer update-in-place (correction) vs new row (e.g. the
            # analyst deliberately changed the window/band and wants both).
            update_ampid = None
            try:
                existing = db.get_amplitudes_for_arid(
                    arid, r.get('amptype', '-'))
            except Exception:
                existing = []
            if existing:
                from PySide6.QtWidgets import QMessageBox
                prev = max(existing, key=lambda e: e.get('ampid', -1))
                box = QMessageBox(dlg)
                box.setWindowTitle('Amplitude Exists')
                box.setText(
                    f'A {r.get("amptype","-")} amplitude already exists for '
                    f'this arrival (ARID {arid}):\n\n'
                    f'    ampid={prev.get("ampid")}   '
                    f'{prev.get("amp"):.4g} {prev.get("units","")}   '
                    f'per={prev.get("per"):.3g} s\n\n'
                    f'Update it with the new measurement, or create an '
                    f'additional row?')
                upd_btn = box.addButton('Update Existing',
                                        QMessageBox.ButtonRole.AcceptRole)
                new_btn = box.addButton('Create New',
                                        QMessageBox.ButtonRole.ActionRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                clicked = box.clickedButton()
                if clicked is upd_btn:
                    update_ampid = int(prev['ampid'])
                elif clicked is not new_btn:
                    return   # cancelled

            if update_ampid is not None:
                db.update_amplitude(update_ampid, {
                    'amp':      round(float(r['amp']), 6),
                    'per':      round(float(r.get('per', -1.0)), 4)
                                if r.get('per', -1.0) > 0 else -1.0,
                    'amptime':  round(float(r.get('amptime', -1.0)), 3)
                                if r.get('amptime', -1.0) > 0 else -1.0,
                    'snr':      round(float(r.get('snr', -1.0)), 3)
                                if r.get('snr', -1.0) > 0 else -1.0,
                    'time':     round(float(r.get('_t_start', -1.0)), 3),
                    'duration': round(float(r.get('_t_end', 0.0)
                                            - r.get('_t_start', 0.0)), 3),
                    'units':    r.get('units', '-'),
                    'chan':     chan[:8] if chan else '-',
                })
                ampid = update_ampid
                _verb = 'updated'
            else:
                ampid = db.add_amplitude(
                    arid     = arid,
                    amp      = r['amp'],
                    per      = r.get('per', -1.0),
                    amptime  = r.get('amptime', -1.0),
                    amptype  = r.get('amptype', '-'),
                    units    = r.get('units', '-'),
                    snr      = r.get('snr', -1.0),
                    start_   = r.get('_t_start', -1.0),
                    duration = r.get('_t_end', 0.0) - r.get('_t_start', 0.0),
                    chan     = chan,
                )
                _verb = 'stored'
            from ..plot.canvas import set_status
            set_status(f'Amplitude {_verb}: ampid={ampid}  {r.get("label","")}')
            from ..signals import _sigs_ref
            _sg = _sigs_ref()
            if _sg is not None:
                _sg.amplitudes_changed.emit()
            dlg.accept()
        except Exception as e:
            res_lbl.setText(f'DB write failed: {e}')
            res_lbl.setStyleSheet(
                f"color:{theme.get('DANGER')}; "
                f"background:{theme.get('BG_PANEL')}; padding:4px 0px;")

    accept_btn.clicked.connect(_accept)

    dlg.exec()
