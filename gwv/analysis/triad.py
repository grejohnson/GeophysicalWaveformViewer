# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/triad.py — array back-azimuth measured at pick time.

Measurement, not detector: when the analyst picks on a hydrophone
channel (SEED instrument D + orientation H, e.g. EDH) that has its
co-located triad elements loaded (e.g. H10N1/N2/N3), the inter-element
time delays around the pick yield a back-azimuth and apparent slowness.
HYDROACOUSTIC ONLY: infrasound (xDF) and seismic picks are deliberately
not measured — measure_pick_azimuth returns None for them.  Infrasound
and seismic array bearings come from the FK / Array Analysis tools.
The result is stored on the arrival (CSS azimuth/delaz/slow/delslo)
where the locator's BAZ rows already read it — the analyst judges the
number; nothing downstream is gated on it here.

Estimator: GCC-PHAT cross-correlation delays + least-squares plane-wave
fit (dsp._tdoa_solution via dsp._compute_fk(method="tdoa")).  For a
3-element triad the delay fit is exact (2 independent delays, 2 unknowns)
with the pair-closure residual driving the covariance — sharper than a
3-element FK beam.  The slowness search spans 0–1 s/km so hydroacoustic
H/T phases (~0.68 s/km, outside the seismic FK grid) are inside it.
"""

import numpy as np

from .. import state as _st

ARRAY_RADIUS_KM = 6.0        # co-location radius
# Measurement window: PRE must exceed the largest physically possible
# inter-element delay (aperture × SMAX) or the Hann taper inside
# _compute_fk crushes the onset of elements the wave reaches BEFORE the
# picked one (verified: 1 s PRE on a 2 km triad at water speed loses the
# early element and the delay fit collapses).  PRE is therefore
# aperture-scaled at measurement time; POST = PRE + SIG_S.
PRE_MIN_S, SIG_S = 1.0, 8.0
SMAX, DS        = 1.0, 0.01  # s/km — grid covers tele P (0.04) … T phase (0.68)
MIN_ELEMENTS    = 3          # 2 elements → 1 delay → underdetermined
# TDOA (GCC-PHAT delay fit) is sharper than a 3-element Bartlett beam on
# clean onsets but cycle-skips in noise (±130° failures at SNR~3 where the
# beam stays within ±20°).  The beam therefore arbitrates: TDOA is kept
# only when it agrees with the Bartlett peak within AGREE_DEG; otherwise
# the beam azimuth is reported with a conservative FK_FALLBACK_DELAZ.
AGREE_DEG         = 30.0
FK_FALLBACK_DELAZ = 20.0


def _element_traces(sta: str, chan: str, t_pick: float):
    """Loaded traces forming an array with *sta*: same channel code,
    distinct stations within ARRAY_RADIUS_KM (SAC stla/stlo coords),
    data covering the measurement window.  None if < MIN_ELEMENTS."""
    from obspy.geodetics import gps2dist_azimuth
    # Generous coverage requirement; the exact window is set after the
    # aperture is known (PRE scales with it).
    t0 = t_pick - (PRE_MIN_S + ARRAY_RADIUS_KM * SMAX)
    t1 = t_pick + (PRE_MIN_S + ARRAY_RADIUS_KM * SMAX + SIG_S)
    cands = {}            # station → (trace, lat, lon)
    ref_coord = None
    for tr in _st.state.get("unique_traces", []):
        s = tr.stats
        if s.channel != chan:
            continue
        try:
            la = float(s.sac["stla"]); lo = float(s.sac["stlo"])
        except (AttributeError, KeyError):
            continue
        if float(s.starttime) > t0 or float(s.endtime) < t1:
            continue      # must cover the measurement window
        if s.station == sta:
            ref_coord = (la, lo)
        if s.station not in cands:
            cands[s.station] = (tr, la, lo)
    if ref_coord is None or len(cands) < MIN_ELEMENTS:
        return None
    out, aperture = [], 0.0
    kept = []
    for _s2, (tr, la, lo) in cands.items():
        d_m, _, _ = gps2dist_azimuth(ref_coord[0], ref_coord[1], la, lo)
        if d_m / 1000.0 <= ARRAY_RADIUS_KM:
            out.append(tr)
            kept.append((la, lo))
    if len({t.stats.station for t in out}) < MIN_ELEMENTS:
        return None
    for i in range(len(kept)):
        for j in range(i + 1, len(kept)):
            d_m, _, _ = gps2dist_azimuth(*kept[i], *kept[j])
            aperture = max(aperture, d_m / 1000.0)
    return out, aperture


def _band_for_slot(slot, traces):
    """Steering band = the filter the analyst is looking at (per-slot
    override else global viewer filter), clamped inside the slowest
    element's Nyquist.  (The TDOA delays themselves are GCC-PHAT full
    band; this band shapes only the Bartlett map / SNR.)"""
    f = _st._slot_filter.get(slot) if slot is not None else None
    fmin = float(f[0] if f else (_st.state.get("freqmin", 0.0) or 0.0))
    fmax = float(f[1] if f else (_st.state.get("freqmax", 0.0) or 0.0))
    nyq = min(tr.stats.sampling_rate for tr in traces) / 2.0
    if fmax <= 0.0 or fmax >= nyq:
        fmax = 0.8 * nyq
    if fmin <= 0.0 or fmin >= fmax:
        fmin = min(0.5, 0.5 * fmax)
    return fmin, fmax


def measure_pick_azimuth(sta: str, chan: str, t_pick: float,
                         slot: int = None) -> dict | None:
    """TDOA back-azimuth for a pick on a hydrophone triad element.

    Returns {azimuth, delaz, slow, delslo, speed_kms, snr, n_sta, band,
    elems} or None when no array / no solution.  slow is s/km (GWV
    convention — matches the FK dialog); delaz/delslo
    are 1-σ from the delay-fit covariance (−1.0 when indeterminate)."""
    # Hydroacoustic triads only (SEED instrument D + orientation H,
    # e.g. EDH).  Infrasound (xDF) and seismic picks are not measured.
    c = (chan or '').strip().upper()
    if len(c) < 3 or c[1] != 'D' or c[2] != 'H':
        return None
    found = _element_traces(sta, chan, t_pick)
    if not found:
        return None
    trs, aperture = found
    from ..dsp import _compute_fk
    fmin, fmax = _band_for_slot(slot, trs)
    pre  = PRE_MIN_S + aperture * SMAX
    post = pre + SIG_S
    # Slice to the window (padded for filter edges) and bandpass to the
    # analyst's band — focuses the GCC-PHAT phase on signal frequencies.
    pool = []
    for tr in trs:
        try:
            from obspy import UTCDateTime
            seg = tr.slice(UTCDateTime(t_pick - pre - 5.0),
                           UTCDateTime(t_pick + post + 5.0)).copy()
            seg.detrend("demean")
            seg.filter("bandpass", freqmin=fmin, freqmax=fmax,
                       corners=4, zerophase=True)
            pool.append(seg)
        except Exception:
            pool.append(tr)
    res_b = _compute_fk(pool, t_pick - pre, t_pick + post,
                        fmin=fmin, fmax=fmax, smax=SMAX, ds=DS,
                        method="bartlett")
    res_t = _compute_fk(pool, t_pick - pre, t_pick + post,
                        fmin=fmin, fmax=fmax, smax=SMAX, ds=DS,
                        method="tdoa")
    res = res_t or res_b
    if res is None:
        return None
    az, slow = float(res["baz_deg"]), float(res["slow"])
    delaz = delslo = -1.0
    estimator = "tdoa"
    tdoa = res_t.get("tdoa") if res_t else None
    if tdoa is not None and slow > 1e-6:
        # Propagate the slowness-vector covariance to polar (az, |s|):
        #   var|s| = (sx²Cxx + 2sxsyCxy + sy²Cyy) / |s|²
        #   var az = (sy²Cxx − 2sxsyCxy + sx²Cyy) / |s|⁴   (radians²)
        C = np.asarray(tdoa["cov"], dtype=float)
        sx, sy = float(tdoa["sx"]), float(tdoa["sy"])
        s2 = sx * sx + sy * sy
        var_s  = (sx*sx*C[0, 0] + 2*sx*sy*C[0, 1] + sy*sy*C[1, 1]) / s2
        var_az = (sy*sy*C[0, 0] - 2*sx*sy*C[0, 1] + sx*sx*C[1, 1]) / (s2*s2)
        delslo = float(np.sqrt(max(var_s, 0.0)))
        delaz  = float(np.degrees(np.sqrt(max(var_az, 0.0))))
        # Floor at the delay-quantization limit (~dt/4 after sub-sample
        # interpolation): a 3-pair fit has 1 DOF and can report deceptively
        # tiny residual covariance, especially for fast (small-delay)
        # arrivals at low sample rates.
        _dt = min(tr.stats.delta for tr in pool)
        _q  = (_dt / 4.0) / max(aperture, 1e-3)
        delslo = max(delslo, float(_q))
        delaz  = max(delaz, float(np.degrees(_q / max(slow, 1e-6))))
    # Beam arbitration (see AGREE_DEG note above)
    if res_b is not None:
        az_b = float(res_b["baz_deg"])
        diff = abs((az - az_b + 180.0) % 360.0 - 180.0)
        if tdoa is None or diff > AGREE_DEG:
            az, slow  = az_b, float(res_b["slow"])
            delaz     = FK_FALLBACK_DELAZ
            delslo    = float(DS * 3.0)
            estimator = "fk"
    return {
        "estimator": estimator,
        "azimuth":   round(az, 2),
        "delaz":     round(delaz, 2),
        "slow":      round(slow, 4),
        "delslo":    round(delslo, 4),
        "speed_kms": (1.0 / slow) if slow > 1e-6 else float("inf"),
        "snr":       float((res_b or res).get("snr", 0.0)),
        "n_sta":     int(res["n_sta"]),
        "band":      (fmin, fmax),
        "elems":     sorted({t.stats.station for t in trs}),
    }
