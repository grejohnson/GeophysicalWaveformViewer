# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
location/geiger.py — Geiger's iterative linearized least-squares locator.

Supports seismic (TauP travel times), infrasound (celerity-based), and
mixed-phenomenology picks.

Norm selection (opts["norm"]):
  "L2"  — damped least squares (default).  Fast, sensitive to outliers.
  "L1"  — iteratively reweighted least squares (IRLS).  Robust to outlier
           picks; each iteration re-weights rows by 1/|residual| using
           separate floors for time (seconds) and azimuth (km) rows.

Jacobian construction:
  Lat/lon columns   — finite difference via TauP perturbation.
  Origin time column — closed form: ∂T/∂t₀ = 1.0 for every time row.
  Depth column       — closed form via TauP ray parameter:
                        ∂T/∂z = cos(takeoff) / v_surface
                             ≈ ray_param_vertical / R_earth
                       where ray_param_vertical is extracted from TauP
                       arrivals[0].  For infrasound/group-velocity phases
                       the depth partial is 0 (surface sources assumed).

Azimuth constraints (opts["use_azimuth"]):
  If a pick dict contains a non-None "azimuth" field (back-azimuth in
  degrees, FROM station TOWARD source) AND opts["use_azimuth"] is True,
  that observation adds an azimuth row to the Jacobian.  The residual is
  the orthogonal distance (km) between the current hypocenter estimate and
  the vertical plane defined by the observed back-azimuth at the station
  (after Mendecki, 1997).

  Row weight: a pick with delaz > 0 (1-σ back-azimuth uncertainty, deg)
  is whitened like a time row — miss / (D·σ_az), with D the current
  station–hypocenter distance, scaled to the time rows' reference
  uncertainty — so a ±2° FK azimuth counts far more than a ±15° noisy
  polarization, and the same bearing error counts less at larger D.
  opts["azimuth_weight"] multiplies that weight (1 = statistical).  A pick
  without delaz keeps the old fixed weight azimuth_weight (1 km of miss ≈
  1 s of time residual).

Azimuth-only picks:
  A pick with "time_defining": False contributes its azimuth row but NO
  time row (e.g. an unreviewed AutoPick associated with timedef 'n' only so
  its back-azimuth can define the location).  Its time residual is still
  reported in result.residuals; rms, ndef and sdobs use time-defining
  picks only.  At least one time-defining pick is needed (origin time).

  Use azimuth constraints when:
    • Ray paths are approximately straight (regional distances, layered
      Earth with no strong lateral gradients).
    • The azimuth comes from a well-constrained FK or polarization result.
  Do NOT use for teleseismic phases where multi-pathing causes the observed
  back-azimuth to deviate significantly from the geometric value.
"""

import numpy as np
from obspy.geodetics.base import gps2dist_azimuth, kilometers2degrees

from .base import LocatorBase, LocationResult

# ── Phase sets ─────────────────────────────────────────────────────────────────
_TAUP_PHASES = {
    "P", "S", "pP", "sP", "pwP", "sS", "pS",
    "Pg", "Pn", "Pb", "Sn", "Sg", "Sb",
    "PP", "PPP", "SS", "SSS", "PcP", "ScS",
    "Pdiff", "PKP", "PKIKP", "PKiKP", "SKS", "SKIKS",
    "SP", "PS", "PPS", "SPP", "PmP",
}
_GV_PHASES = {
    "Lg": 3.5, "Rg": 3.1,
    "LQ": 4.4, "LR": 3.7,
    "T":  1.48,
}
# Local distances: TauP names the direct crustal ray by its UPGOING leg
# ('p'/'s') and returns no Pg/P/S/Sg there (iasp91, 9.9 km source: no 'Pg'
# inside ~1°) — every such pick was silently dropped and nearby-station
# events failed to locate.  Request the upgoing code too; TauP sorts by
# time, so arrs[0] is the earliest — same fold as predictions._fold_upgoing.
_UPGOING_ALIAS = {"Pg": "p", "P": "p", "Sg": "s", "S": "s"}


def _taup_phase_list(phase):
    up = _UPGOING_ALIAS.get(phase)
    return [phase, up] if up else [phase]


# Direct / tropospheric group (constants.INFRASOUND_PHASE_GROUPS) — FK and
# Array Analysis accept picks as 'I' by default, so all three must reach
# the time fit; stratospheric/thermospheric returns stay excluded.
_INFRA_PHASES = {"I", "Itr", "Iw"}

# ── Finite-difference step sizes (lat/lon only; dep and time are closed-form) ──
_DLAT       = 0.01    # degrees (~1.1 km)
_DLON       = 0.01    # degrees
_KM_PER_DEG = 111.195
_R_EARTH_KM = 6371.0

# ── IRLS floors — separate units for time and azimuth rows ────────────────────
_IRLS_EPS_S  = 1e-3   # seconds  — floor for time residuals
_IRLS_EPS_KM = 0.10   # km       — floor for azimuth residuals

# ── Azimuth row whitening ─────────────────────────────────────────────────────
_AZ_SIGMA_FLOOR_KM = 0.5   # km — σ of the bearing line never below this


def _time_defining(p) -> bool:
    """A pick's TIME enters the fit unless it is marked azimuth-only."""
    return bool(p.get("time_defining", True))


def _delaz(p) -> float:
    try:
        d = p.get("delaz")
        return float(d) if d is not None else -1.0
    except (TypeError, ValueError):
        return -1.0


def _wrap_latlon(lat, lon):
    """Keep a trial hypocenter on the globe: clamp lat inside ±89.9° (also
    avoids the cos(lat)→0 blow-up in the lon update) and wrap lon to ±180°.
    Without this a large Gauss-Newton step can push lat past ±90° and
    gps2dist_azimuth raises 'lat1 out of bounds' mid-iteration."""
    lat = float(np.clip(lat, -89.9, 89.9))
    lon = (float(lon) + 180.0) % 360.0 - 180.0
    return lat, lon


# ── Solvers ────────────────────────────────────────────────────────────────────

def _damped_solve(A, b, lam):
    """Solve (AᵀA + λI)x = Aᵀb, return x."""
    n = A.shape[1]
    AtA = A.T @ A
    try:
        x = np.linalg.solve(AtA + lam * np.eye(n), A.T @ b)
    except np.linalg.LinAlgError:
        x = np.linalg.lstsq(AtA + lam * np.eye(n), A.T @ b, rcond=None)[0]
    return x


def _solve_L2(J, r, lam):
    """Damped least squares."""
    return _damped_solve(J, r, lam)


def _solve_L1(J, r, lam, n_time, max_irls=5, az_floors=None):
    """
    Iteratively reweighted least squares (L1 approximation).
    Uses separate IRLS floors for time rows (seconds) and azimuth rows so
    that the two observation types are weighted fairly.  *az_floors*: one
    floor per azimuth row — _IRLS_EPS_S for a delaz-whitened row (already
    in seconds-like units), _IRLS_EPS_KM for a fixed-weight row (km);
    None = _IRLS_EPS_KM for all (old behaviour).
    Returns dm.
    """
    n_obs    = len(r)
    n_params = J.shape[1]
    w        = np.ones(n_obs)

    for _ in range(max_irls):
        W    = np.diag(w)
        JtW  = J.T @ W
        JtWJ = JtW @ J
        try:
            dm = np.linalg.solve(JtWJ + lam * np.eye(n_params), JtW @ r)
        except np.linalg.LinAlgError:
            dm = np.linalg.lstsq(
                JtWJ + lam * np.eye(n_params), JtW @ r, rcond=None
            )[0]
        r_new = r - J @ dm
        # Time rows: floor in seconds; azimuth rows: floor in km
        w[:n_time] = 1.0 / np.maximum(np.abs(r_new[:n_time]), _IRLS_EPS_S)
        if n_obs > n_time:
            floors = (np.asarray(az_floors, float) if az_floors is not None
                      and len(az_floors) == n_obs - n_time else _IRLS_EPS_KM)
            w[n_time:] = 1.0 / np.maximum(np.abs(r_new[n_time:]), floors)

    return dm


# ── Main locator ───────────────────────────────────────────────────────────────

# If the first run fails (no convergence, or RMS above this), retry from a
# seed at the station-network centroid — rescues far-off initial origins.
_RETRY_RMS_S = 5.0

# Fixed-depth travel-time curves: (model, phase, depth) → (degs, tts).  One
# TauP sweep (~960 calls, ~4 s) amortizes thousands of per-iteration
# get_travel_times calls when depth is fixed.  Nodes are dense near the
# source, where the direct-ray curve bends hardest: a uniform 0.25° grid
# put local (< 0.3°) predictions up to 0.5 s off.
_TT_GRID_NODES  = np.unique(np.concatenate([
    np.arange(0.0, 1.0, 0.01),       # local: linear error ≲ 3 ms
    np.arange(1.0, 10.0, 0.05),      # regional
    np.arange(10.0, 180.0 + 1e-6, 0.25)]))
_TT_CURVE_CACHE = {}


def _taup_model(model):
    """TauPyModel from analysis/velmodel's app-wide cache — built-ins by name,
    saved local models (PANDA, …) from their .npz."""
    from ..analysis.velmodel import taup_model
    return taup_model(model)


def _tt_curve(model, phase, depth_km):
    # model_version: a re-imported model under the same name gets new curves
    from ..analysis.velmodel import model_version
    key = (model, model_version(model), phase, round(float(depth_km), 2))
    cur = _TT_CURVE_CACHE.get(key)
    if cur is None:
        taup = _taup_model(model)
        degs = _TT_GRID_NODES
        tts  = np.full(len(degs), np.nan)
        for i, dg in enumerate(degs):
            try:
                arrs = taup.get_travel_times(
                    source_depth_in_km=max(0.0, float(depth_km)),
                    distance_in_degree=max(0.001, float(dg)),
                    phase_list=_taup_phase_list(phase))
                if arrs:
                    tts[i] = min(a.time for a in arrs)
            except Exception:
                pass
        cur = _TT_CURVE_CACHE[key] = (degs, tts)
        n_ok = int(np.sum(np.isfinite(tts)))
        print(f"  [GEIGER] cached {phase} TT curve ({model}, z={depth_km:g} km,"
              f" {n_ok}/{len(degs)} nodes)")
    return cur


def _tt_from_curve(model, phase, depth_km, dist_deg):
    """Linear interpolation on the cached curve.  Returns None where either
    bracketing node has no arrival (shadow zones stay shadow zones — never
    bridged), matching direct-TauP behavior."""
    degs, tts = _tt_curve(model, phase, depth_km)
    x = float(dist_deg)
    i0 = int(np.clip(np.searchsorted(degs, x, side='right') - 1, 0, len(degs) - 2))
    t0, t1 = tts[i0], tts[i0 + 1]
    if not (np.isfinite(t0) and np.isfinite(t1)):
        return None
    frac = (x - degs[i0]) / (degs[i0 + 1] - degs[i0])
    return float(t0 + frac * (t1 - t0))


class GeigerLocator(LocatorBase):
    name        = "Geiger"
    description = "Iterative linearized least-squares (Geiger's method)"
    supports_depth = True

    def locate(self, picks, stations, initial_origin, options=None):
        """Run from the user's origin; if that fails, retry from a
        station-centroid seed and report whichever fits better.  A retry
        is always disclosed via result.note and the algorithm string."""
        res = self._locate_once(picks, stations, initial_origin, options)
        if res is not None and res.converged and res.rms <= _RETRY_RMS_S:
            return res

        seed = self._centroid_seed(picks, stations, initial_origin, options)
        if seed is None:
            return res
        res2 = self._locate_once(picks, stations, seed, options)
        if res2 is not None and (res is None or res2.rms < res.rms):
            res2.algorithm += "+cseed"
            res2.note = ("Initial origin did not converge — solution re-seeded "
                         "from the station-network centroid.")
            return res2
        return res

    def _centroid_seed(self, picks, stations, initial_origin, options):
        """Build a starting origin at the mean station position with a
        closed-form origin time (median of obs − predicted travel time)."""
        opts      = options or {}
        model     = opts.get("model", "iasp91")
        infra_cel = opts.get("infra_celerity", 0.310)
        used = [p for p in picks if p.get("sta", "").strip() in stations
                and _time_defining(p)]
        if not used:
            return None
        stas = {p["sta"].strip() for p in used}
        lat0 = float(np.mean([stations[s]["lat"] for s in stas]))
        lon0 = float(np.mean([stations[s]["lon"] for s in stas]))
        dep0 = float(initial_origin.get("depth", 0.0) or 0.0)

        taup  = _taup_model(model)
        diffs = []
        for p in used:
            s = stations[p["sta"].strip()]
            dist_m, _, _ = gps2dist_azimuth(lat0, lon0, s["lat"], s["lon"])
            dist_km = dist_m / 1000.0
            ph, tt = p["phase"], None
            if ph in _TAUP_PHASES:
                if opts.get("fix_depth"):
                    tt = _tt_from_curve(model, ph, dep0,
                                        kilometers2degrees(dist_km))
                else:
                    try:
                        arrs = taup.get_travel_times(
                            source_depth_in_km=max(0.0, dep0),
                            distance_in_degree=max(0.001,
                                                   kilometers2degrees(dist_km)),
                            phase_list=_taup_phase_list(ph))
                        if arrs:
                            tt = arrs[0].time
                    except Exception:
                        pass
            elif ph in _INFRA_PHASES:
                tt = dist_km / infra_cel
            elif ph in _GV_PHASES:
                tt = dist_km / _GV_PHASES[ph]
            if tt is not None:
                diffs.append(p["time"] - tt)
        if not diffs:
            return None
        return {"lat": lat0, "lon": lon0, "depth": dep0,
                "time": float(np.median(diffs))}

    def _locate_once(self, picks, stations, initial_origin, options=None):
        opts = {
            "max_iter":       100,     # teleseismic P-only free depth needs ~60–100
                                       # (depth/origin-time trade-off); local ≪ 30
            "damping":        0.1,
            "convergence_km": 0.1,
            "convergence_s":  0.05,
            "fix_depth":      False,
            "depth_km":       0.0,
            "model":          "iasp91",
            "infra_celerity": 0.310,   # km/s
            "confidence":     0.90,
            "norm":           "L2",    # "L1" or "L2"
            "use_azimuth":    False,   # include FK/polarization BAZ constraints
            "azimuth_weight": 1.0,     # weight of each azimuth row vs time rows
        }
        if options:
            opts.update(options)

        use_L1  = opts["norm"].upper() == "L1"
        use_baz = bool(opts["use_azimuth"])

        # ── Filter picks ───────────────────────────────────────────────────────
        valid_picks = [p for p in picks
                       if p.get("sta", "").strip() in stations]
        if len(valid_picks) < 3:
            return None
        # Time rows: every pick not marked azimuth-only
        time_picks = [p for p in valid_picks if _time_defining(p)]
        if not time_picks:
            return None                      # origin time needs a time row

        fix_depth = opts["fix_depth"]
        n_params  = 3 if fix_depth else 4

        if len(valid_picks) < n_params:
            return None

        # ── Separate azimuth picks ─────────────────────────────────────────────
        baz_picks = []
        if use_baz:
            for p in valid_picks:
                az = p.get("azimuth")
                if az is None:
                    continue
                try:
                    # CSS null azimuth is -1.0 — a valid float but NOT an
                    # observation; without this guard every unmeasured pick
                    # would inject a bogus "-1°" bearing into the Jacobian.
                    if float(az) >= 0.0:
                        baz_picks.append(p)
                except (TypeError, ValueError):
                    pass

        # ── Initial guess ──────────────────────────────────────────────────────
        lat   = float(initial_origin["lat"])
        lon   = float(initial_origin["lon"])
        dep   = float(opts["depth_km"]) if fix_depth else float(initial_origin["depth"])
        otime = float(initial_origin["time"])

        taup      = _taup_model(opts["model"])
        infra_cel = opts["infra_celerity"]
        az_wt     = float(opts["azimuth_weight"])
        # Reference time uncertainty (s) of the normalized time rows: they
        # are weighted (1/dt)/mean(1/dt), i.e. whitened and scaled by
        # 1/mean(1/dt) — azimuth rows with a delaz get the same scale.
        _inv_dt = [1.0 / max(float(p.get("uncertainty", -1.0)), 0.01)
                   if float(p.get("uncertainty", -1.0)) > 0 else 1.0
                   for p in time_picks]
        t_ref = 1.0 / float(np.mean(_inv_dt))

        # ── Travel-time predictor ──────────────────────────────────────────────
        def _predict(sta, phase, o_lat, o_lon, o_dep, o_time):
            s = stations[sta]
            try:
                dist_m, _, _ = gps2dist_azimuth(o_lat, o_lon,
                                                s["lat"], s["lon"])
            except Exception:
                return None, None   # off-globe trial point → no prediction
            dist_km  = dist_m / 1000.0
            dist_deg = kilometers2degrees(dist_km)
            if phase in _TAUP_PHASES:
                if fix_depth:
                    # Depth never moves → cached TT curve, no per-call TauP.
                    # (The depth partial needs the TauP arrival object, but
                    # it is unused when depth is fixed.)
                    tt = _tt_from_curve(opts["model"], phase, o_dep, dist_deg)
                    return (o_time + tt, None) if tt is not None else (None, None)
                try:
                    arrs = taup.get_travel_times(
                        source_depth_in_km=max(0.0, o_dep),
                        distance_in_degree=max(0.001, dist_deg),
                        phase_list=_taup_phase_list(phase),
                    )
                    if arrs:
                        return o_time + arrs[0].time, arrs[0]
                except Exception:
                    pass
                return None, None
            elif phase in _INFRA_PHASES:
                t = o_time + (dist_km / infra_cel if dist_km >= 0.01 else 0.0)
                return t, None
            elif phase in _GV_PHASES:
                t = o_time + (dist_km / _GV_PHASES[phase] if dist_km >= 0.01 else 0.0)
                return t, None
            return None, None

        # ── Closed-form depth partial via TauP ray parameter ──────────────────
        def _dT_dz(arr):
            """
            ∂T/∂z (s/km) from the TauP arrival: minus the vertical slowness
            at the source, η = cos(i)/v = p_h·cot(i) with p_h = ray_param /
            r_source (s/km) and i the takeoff angle from the downward
            vertical.  A downgoing ray (i < 90°) gets SHORTER as the source
            deepens (∂T/∂z < 0); an upgoing one (direct p/s at local
            distances, i > 90°) gets LONGER (∂T/∂z > 0).  (Sign was reversed
            before 2026-12-26 — free-depth solves pushed depth the wrong way
            and stalled; verified against TauP finite differences.)
            """
            if arr is None:
                return 0.0
            try:
                p_rad    = float(arr.ray_param)          # s/rad
                takeoff  = float(arr.takeoff_angle)      # degrees
                takeoff_r = np.radians(takeoff)
                sin_t    = np.sin(takeoff_r)
                if abs(sin_t) < 1e-9:
                    return 0.0
                r_src = _R_EARTH_KM - float(getattr(arr, 'source_depth', 0.0) or 0.0)
                p_h   = p_rad / r_src                    # horizontal slowness, s/km
                return float(-np.cos(takeoff_r) * p_h / sin_t)
            except Exception:
                return 0.0

        # ── Azimuth residual (after Mendecki, 1997) ───────────────────────────
        def _az_residual(sta, obs_baz_deg, o_lat, o_lon):
            """
            Orthogonal distance (km) from current hypocenter to the vertical
            plane defined by the observed back-azimuth at the station.
            Positive = source is to the right of the observed bearing.
            """
            s = stations[sta]
            try:
                dist_m, az_to_sta, _ = gps2dist_azimuth(o_lat, o_lon,
                                                        s["lat"], s["lon"])
            except Exception:
                return 0.0   # off-globe trial point
            dist_km = dist_m / 1000.0
            if dist_km < 0.01:
                return 0.0
            az_r  = np.radians(az_to_sta)
            dx    = dist_km * np.sin(az_r)   # East km
            dy    = dist_km * np.cos(az_r)   # North km
            baz_r = np.radians(obs_baz_deg % 360.0)
            return float(dx * np.cos(baz_r) - dy * np.sin(baz_r))

        def _az_jacobian_row(sta, obs_baz_deg, o_lat, o_lon):
            """
            Finite-difference partial derivatives of the azimuth residual
            w.r.t. [dlat_km, dlon_km, (ddep,) dt].
            Depth and time partials are always 0 for azimuth rows.
            """
            row = np.zeros(n_params)
            r0  = _az_residual(sta, obs_baz_deg, o_lat, o_lon)

            lat_p = o_lat + _DLAT
            rp    = _az_residual(sta, obs_baz_deg, lat_p, o_lon)
            row[0] = (rp - r0) / (_DLAT * _KM_PER_DEG)

            lon_p = o_lon + _DLON
            rq    = _az_residual(sta, obs_baz_deg, o_lat, lon_p)
            row[1] = (rq - r0) / (_DLON * _KM_PER_DEG
                                   * np.cos(np.radians(o_lat)))
            # depth col (if present) and time col stay 0
            return row

        def _az_weight(p, o_lat, o_lon):
            """Row weight of pick *p*'s azimuth at trial hypocenter
            (o_lat, o_lon): az_wt · t_ref / (D · σ_az) with σ_az = delaz,
            else the fixed az_wt (no delaz)."""
            d_az = _delaz(p)
            if d_az <= 0:
                return az_wt
            s = stations[p["sta"]]
            try:
                dist_m, _, _ = gps2dist_azimuth(o_lat, o_lon, s["lat"], s["lon"])
            except Exception:
                return az_wt
            s_km = max(dist_m / 1000.0 * np.radians(d_az), _AZ_SIGMA_FLOOR_KM)
            return az_wt * t_ref / s_km

        # ── Objective at an arbitrary trial model ─────────────────────────────
        # Must match what the solve minimizes: time residuals PLUS the
        # (weighted) azimuth rows.  With time-only RMS here, any Gauss-
        # Newton step that trades time fit for azimuth fit is rejected by
        # the line search and the locator freezes at the initial origin
        # whenever use_azimuth is on.
        def _obj_at(la, lo, dp, ot):
            sq = []
            for p in time_picks:
                tp, _ = _predict(p["sta"], p["phase"], la, lo, dp, ot)
                if tp is not None:
                    sq.append((p["time"] - tp) ** 2)
            for p in baz_picks:
                sq.append((_az_weight(p, la, lo) * _az_residual(
                    p["sta"], float(p["azimuth"]), la, lo)) ** 2)
            return float(np.sqrt(np.mean(sq))) if sq else np.inf

        # ── Weighted system at one trial hypocenter ───────────────────────────
        # Forward model + Jacobian with deltim / azimuth row weights applied.
        # Used by every iteration AND once more at the final hypocenter, so
        # the covariance is built from exactly the rows the solver fitted.
        def _build_system(lat, lon, dep, otime, fix_depth, n_params):
            # Forward model
            obs_times  = []
            pred_times = []
            arr_cache  = []   # TauP arrival objects for closed-form depth partial
            pick_refs  = []

            for p in time_picks:
                t_pred, arr = _predict(p["sta"], p["phase"],
                                       lat, lon, dep, otime)
                if t_pred is None:
                    continue
                obs_times.append(p["time"])
                pred_times.append(t_pred)
                arr_cache.append(arr)
                pick_refs.append(p)

            n_time = len(obs_times)
            # Time rows fix origin time (and depth); azimuth rows only
            # constrain the epicentre — enough of both, or no solve.
            if (n_time < max(1, n_params - 2)
                    or n_time + len(baz_picks) < n_params):
                return None

            obs_t  = np.array(obs_times)
            pred_t = np.array(pred_times)
            r_time = obs_t - pred_t

            # Azimuth observations
            r_baz    = []
            baz_refs = []
            baz_w    = []
            if baz_picks:
                for p in baz_picks:
                    obs_baz = float(p["azimuth"])
                    r_az    = _az_residual(p["sta"], obs_baz, lat, lon)
                    w_az    = _az_weight(p, lat, lon)
                    r_baz.append(r_az * w_az)
                    baz_refs.append(p)
                    baz_w.append(w_az)

            n_baz = len(r_baz)
            n_obs = n_time + n_baz

            # Build Jacobian
            J = np.zeros((n_obs, n_params), dtype=np.float64)
            r = np.zeros(n_obs,            dtype=np.float64)
            r[:n_time] = r_time

            # ── Lat column (col 0) — finite difference ─────────────────────
            lat_p = lat + _DLAT
            for i, (p, pt) in enumerate(zip(pick_refs, pred_times)):
                tp, _ = _predict(p["sta"], p["phase"], lat_p, lon, dep, otime)
                if tp is not None:
                    J[i, 0] = (tp - pt) / (_DLAT * _KM_PER_DEG)

            # ── Lon column (col 1) — finite difference ─────────────────────
            lon_p  = lon + _DLON
            cos_lat = np.cos(np.radians(lat))
            for i, (p, pt) in enumerate(zip(pick_refs, pred_times)):
                tp, _ = _predict(p["sta"], p["phase"], lat, lon_p, dep, otime)
                if tp is not None:
                    J[i, 1] = (tp - pt) / (_DLON * _KM_PER_DEG * cos_lat)

            # ── Depth column — closed form via ray parameter ───────────────
            if not fix_depth:
                dep_col = 2
                for i, arr in enumerate(arr_cache):
                    J[i, dep_col] = _dT_dz(arr)
                    # infrasound / group-velocity: depth partial stays 0

            # ── Time column — closed form: ∂T/∂t₀ = 1 for all time rows ──
            time_col = 2 if fix_depth else 3
            J[:n_time, time_col] = 1.0

            # ── Azimuth rows ───────────────────────────────────────────────
            # Sign: time rows follow r = obs − pred, so J·dm = r zeroes
            # them.  The azimuth "observation" is resid = 0, hence the RHS
            # must be −resid with J = ∂resid/∂m — storing +resid flips the
            # constraint and pushes the hypocenter AWAY from the observed
            # bearing (verified: one GN step doubled the plane distance).
            for k, (p, rv, w_az) in enumerate(zip(baz_refs, r_baz, baz_w)):
                row_idx = n_time + k
                r[row_idx] = -rv
                J[row_idx, :] = _az_jacobian_row(
                    p["sta"], float(p["azimuth"]), lat, lon
                ) * w_az

            # ── Apply deltim weighting to time rows ─────────────────────
            # Picks with deltim > 0 are weighted by 1/deltim (tighter picks
            # have more influence).  Picks with deltim <= 0 (unknown) get
            # equal weight (1.0), preserving backward compatibility.
            w = np.ones(n_obs, dtype=np.float64)
            for i, p in enumerate(pick_refs):
                _dt = float(p.get("uncertainty", -1.0))
                if _dt > 0:
                    w[i] = 1.0 / max(_dt, 0.01)
            # Normalize time weights so mean = 1 (avoids inflating/deflating
            # the damping parameter relative to the azimuth rows)
            _w_time = w[:n_time]
            _w_mean = _w_time.mean()
            if _w_mean > 0:
                w[:n_time] = _w_time / _w_mean
            # Apply weights: scale each row of J and r
            J = J * w[:, None]
            r = r * w
            return J, r, r_time, r_baz, n_time

        # ── Main iteration loop ────────────────────────────────────────────────
        converged = False
        iteration = 0
        best      = None      # best-RMS iterate (divergence guard)
        best_rms  = np.inf

        for iteration in range(1, opts["max_iter"] + 1):

            system = _build_system(lat, lon, dep, otime, fix_depth, n_params)
            if system is None:
                return None
            J, r, r_time, r_baz, n_time = system
            n_baz = len(r_baz)

            # ── Solve ──────────────────────────────────────────────────────
            lam = opts["damping"] / (1.0 + iteration)
            if use_L1:
                dm = _solve_L1(J, r, lam, n_time, az_floors=[
                    _IRLS_EPS_S if _delaz(p) > 0 else _IRLS_EPS_KM
                    for p in baz_picks])
            else:
                dm = _solve_L2(J, r, lam)

            # ── Track the best-objective iterate (divergence guard) ───────
            # Objective of the CURRENT model (time + weighted azimuth rows).
            rms_cur = float(np.sqrt(np.mean(
                np.concatenate([r_time, np.asarray(r_baz)])**2
                if r_baz else r_time**2)))
            if rms_cur < best_rms:
                best_rms = rms_cur
                best = (lat, lon, dep, otime, fix_depth, n_params)

            # ── Update model ───────────────────────────────────────────────
            if fix_depth:
                dlat_km, dlon_km, dt = dm[0], dm[1], dm[2]
                ddep = 0.0
            else:
                dlat_km, dlon_km, ddep, dt = dm[0], dm[1], dm[2], dm[3]

            # ── Backtracking line search (scale-free) ──────────────────────
            # Accept the full Gauss-Newton step only if it does not increase
            # the RMS; otherwise halve it (up to 4 times).  Prevents wild
            # overshoot/divergence from a far-off initial origin without
            # imposing any fixed step-length limit.
            frac = 1.0
            for _ in range(5):
                lat_t   = lat + (dlat_km * frac) / _KM_PER_DEG
                lon_t   = lon + (dlon_km * frac) / (_KM_PER_DEG
                                                    * np.cos(np.radians(lat_t)))
                lat_t, lon_t = _wrap_latlon(lat_t, lon_t)
                dep_t   = max(0.0, dep + ddep * frac)
                otime_t = otime + dt * frac
                if _obj_at(lat_t, lon_t, dep_t, otime_t) <= rms_cur:
                    break
                frac *= 0.5
            if frac < 1.0:
                dlat_km *= frac
                dlon_km *= frac
                ddep    *= frac
                dt      *= frac

            lat   += dlat_km / _KM_PER_DEG
            lon   += dlon_km / (_KM_PER_DEG * np.cos(np.radians(lat)))
            lat, lon = _wrap_latlon(lat, lon)
            dep   += ddep
            otime += dt

            if dep < 0:
                dep = 0.0
                if not fix_depth and ddep < -0.5:
                    fix_depth  = True
                    n_params   = 3

            # ── Convergence ────────────────────────────────────────────────
            spatial_shift = np.sqrt(dlat_km**2 + dlon_km**2 + ddep**2)
            if (spatial_shift < opts["convergence_km"]
                    and abs(dt) < opts["convergence_s"]):
                converged = True
                break

        # ── Divergence guard: fall back to the best-RMS iterate ───────────────
        # If iteration stopped without converging (max_iter hit) and a better
        # model was seen along the way, report that one instead of wherever
        # the final step landed.
        if not converged and best is not None and _obj_at(lat, lon, dep, otime) > best_rms:
            lat, lon, dep, otime, fix_depth, n_params = best

        # ── Final residuals ────────────────────────────────────────────────────
        residuals  = {}
        final_pred = []
        final_obs  = []
        for p in valid_picks:
            t_pred, _ = _predict(p["sta"], p["phase"], lat, lon, dep, otime)
            if t_pred is not None:
                arid = p.get("arid")
                if arid is not None:
                    # reported for every pick (azimuth-only ones too, for
                    # display) — only time-defining ones enter rms / ndef
                    residuals[arid] = float(p["time"] - t_pred)
                if _time_defining(p):
                    final_pred.append(t_pred)
                    final_obs.append(p["time"])

        n = len(final_obs)
        n_assoc = len(valid_picks)
        rms = float(np.sqrt(np.mean(
            (np.array(final_obs) - np.array(final_pred))**2
        ))) if n > 0 else 999.0

        # ── Covariance ─────────────────────────────────────────────────────────
        sxx = syy = szz = stt = sxy = sxz = syz = stx = sty = stz = -1.0
        smajax = sminax = strike_val = sdepth = stime_val = sdobs = -1.0

        # Rebuild the weighted system AT THE FINAL HYPOCENTER so that σ² and
        # JᵀJ come from the same rows (times AND bearings), the same deltim
        # weights, and the same model.  For L1 the IRLS weights are NOT used
        # here: 1/|r| weights explode for near-perfect picks and collapse the
        # ellipse.  Both norms report the standard least-squares covariance
        # at their solution: C = σ²(JᵀJ)⁻¹, σ² = Σr̃² / (n_obs − n_par).
        system_f = _build_system(lat, lon, dep, otime, fix_depth, n_params)
        if system_f is not None:
            J_f, r_f, r_time_f, _, _ = system_f
            n_eff = len(r_f)
        else:
            n_eff = 0

        # sdobs (CSS origerr): arrival-time residuals only, unweighted, in
        # SECONDS — azimuth rows and deltim weights stay out of it.
        if system_f is not None and len(r_time_f) > n_params:
            sdobs = float(np.sqrt(
                np.sum(r_time_f ** 2) / (len(r_time_f) - n_params)))

        if n_eff > n_params:
            sigma2 = float(np.sum(r_f ** 2) / (n_eff - n_params))

            # Confidence scaling factors
            # 2D ellipse (horizontal): chi-squared with 2 DOF
            # 1D intervals (depth, time): normal distribution (z-score)
            from scipy.stats import chi2, norm as sp_norm
            conf      = float(opts["confidence"])
            k_2d      = float(np.sqrt(chi2.ppf(conf, df=2)))
            k_1d      = float(sp_norm.ppf(0.5 + conf / 2.0))

            try:
                C = sigma2 * np.linalg.inv(J_f.T @ J_f)
                if fix_depth:
                    sxx = float(C[0, 0])
                    syy = float(C[1, 1])
                    stt = float(C[2, 2])
                    sxy = float(C[0, 1])
                    stx = float(C[2, 0])
                    sty = float(C[2, 1])
                    stime_val = float(np.sqrt(max(0, stt)) * k_1d)
                else:
                    sxx = float(C[0, 0])
                    syy = float(C[1, 1])
                    szz = float(C[2, 2])
                    stt = float(C[3, 3])
                    sxy = float(C[0, 1])
                    sxz = float(C[0, 2])
                    syz = float(C[1, 2])
                    stx = float(C[3, 0])
                    sty = float(C[3, 1])
                    stz = float(C[3, 2])
                    sdepth    = float(np.sqrt(max(0, szz)) * k_1d)
                    stime_val = float(np.sqrt(max(0, stt)) * k_1d)

                # Error ellipse scaled to confidence level
                C2 = np.array([[sxx, sxy], [sxy, syy]])
                eigvals, eigvecs = np.linalg.eigh(C2)
                eigvals    = np.maximum(eigvals, 0.0)
                smajax     = float(np.sqrt(eigvals[1]) * k_2d)
                sminax     = float(np.sqrt(eigvals[0]) * k_2d)
                # CSS origerr.strike: degrees clockwise from NORTH.
                # Param order is (lat, lon) → eigvec[0] = north, [1] = east,
                # so azimuth = atan2(east, north).  (Was atan2(north, east),
                # the math angle from east — wrong by 90° − 2θ.)
                strike_val = float(
                    np.degrees(np.arctan2(eigvecs[1, 1], eigvecs[0, 1])) % 180
                )
            except np.linalg.LinAlgError:
                pass

        algo = f"Geiger-{opts['norm'].upper()}"
        if use_baz and n_baz:
            algo += f"+BAZ({n_baz})"

        return LocationResult(
            lat=lat, lon=lon, depth=dep, time=otime,
            rms=rms, nass=n_assoc, ndef=n,
            converged=converged, iterations=iteration,
            residuals=residuals,
            sxx=sxx, syy=syy, szz=szz, stt=stt,
            sxy=sxy, sxz=sxz, syz=syz,
            stx=stx, sty=sty, stz=stz,
            sdobs=sdobs, smajax=smajax, sminax=sminax,
            strike=strike_val, sdepth=sdepth, stime=stime_val,
            conf=opts["confidence"],
            algorithm=algo,
        )
