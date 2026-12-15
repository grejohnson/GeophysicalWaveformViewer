# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
CSS 3.0 / IDC instrument response support.

Reads the response files pointed to by instrument.dir/dfile (rsptype
paz / fap / pazfir — the IDC "calibration response file" format used by
GEOtool/SEAtools datasets), builds ObsPy Response objects scaled by
instrument.ncalib/ncalper, and assembles an Inventory from the CSS
sensor + instrument + site tables so the existing StationXML-based
response-removal path (dsp.process_trace, Response dialog, amplitude
measurements) works unchanged on pure-CSS datasets.

File format parsed (blocks separated by header lines):

    # comment
    theoretical  1   instrument    paz
    <A0 normalization>
    <npoles>
    re  im  [err_re  err_im]        × npoles   (rad/s)
    <nzeros>
    re  im  [err_re  err_im]        × nzeros
    theoretical  2   digitizer     fir
    ...                                        (FIR blocks are skipped —
                                                decimation FIRs are flat
                                                in the passband)
    measured     1   instrument    fap
    <ntriplets>
    freq  amp  phase  [err_amp err_phase]      × ntriplets

Units convention (CSS 3.0 / IDC):
  - seismic channels:    ncalib = nm/count at period ncalper → displacement
  - infrasound channels: ncalib = Pa/count at period ncalper
"""

import os

import numpy as np

from ..constants import dbg as _dbg


# ── Response file parser ───────────────────────────────────────────────────────

_BLOCK_TYPES = ('paz', 'fap', 'fir', 'iir')


def _floats(line):
    """Parse all whitespace-separated floats on a line (Fortran D-exponents ok)."""
    return [float(t.replace('d', 'e').replace('D', 'E'))
            for t in line.split()]


def parse_css_response_file(path: str) -> list[dict]:
    """
    Parse an IDC/CSS response file into a list of block dicts:
      {'type': 'paz', 'a0': float, 'poles': [complex], 'zeros': [complex]}
      {'type': 'fap', 'freqs': [...], 'amps': [...], 'phases': [...]}
    FIR/IIR blocks are recognised and skipped.
    """
    lines = []
    with open(path, 'r', errors='replace') as f:
        for raw in f:
            s = raw.strip()
            if s and not s.startswith('#') and not s.startswith('('):
                lines.append(s)

    def _is_header(s):
        toks = s.split()
        return (len(toks) >= 2 and toks[-1].lower() in _BLOCK_TYPES
                and toks[0].lower() in ('theoretical', 'measured'))

    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        if not _is_header(lines[i]):
            i += 1
            continue
        btype = lines[i].split()[-1].lower()
        i += 1
        try:
            if btype == 'paz':
                a0 = _floats(lines[i])[0]; i += 1
                npoles = int(_floats(lines[i])[0]); i += 1
                poles = []
                for _ in range(npoles):
                    v = _floats(lines[i]); i += 1
                    poles.append(complex(v[0], v[1]))
                nzeros = int(_floats(lines[i])[0]); i += 1
                zeros = []
                for _ in range(nzeros):
                    v = _floats(lines[i]); i += 1
                    zeros.append(complex(v[0], v[1]))
                blocks.append({'type': 'paz', 'a0': a0,
                               'poles': poles, 'zeros': zeros})
            elif btype == 'fap':
                ntrip = int(_floats(lines[i])[0]); i += 1
                freqs, amps, phases = [], [], []
                for _ in range(ntrip):
                    v = _floats(lines[i]); i += 1
                    freqs.append(v[0]); amps.append(v[1]); phases.append(v[2])
                blocks.append({'type': 'fap', 'freqs': freqs,
                               'amps': amps, 'phases': phases})
            else:
                # FIR/IIR: skip forward to the next block header.
                while i < n and not _is_header(lines[i]):
                    i += 1
                _dbg(1, f"css_response: skipped {btype} block in "
                        f"{os.path.basename(path)} (flat in passband)")
        except (IndexError, ValueError) as exc:
            print(f"  css_response: parse error in {path}: {exc}")
            break
    return blocks


# ── Response construction ──────────────────────────────────────────────────────

def _is_infrasound_chan(chan: str) -> bool:
    from ..constants import is_pressure_chan
    return is_pressure_chan(chan)


def build_response(blocks: list[dict], ncalib: float, ncalper: float,
                   chan: str, calratio: float = 1.0):
    """
    Build an ObsPy Response from parsed blocks + CSS calibration values.
    Returns None if the blocks are unusable.
    """
    from obspy.core.inventory.response import (
        Response, InstrumentSensitivity, PolesZerosResponseStage,
        ResponseListResponseStage, ResponseListElement)

    infra = _is_infrasound_chan(chan)
    input_units = 'PA' if infra else 'M'
    fnorm = 1.0 / ncalper if ncalper and ncalper > 0 else 1.0

    # Overall sensitivity in counts per SI input unit.
    # ncalib = nm/count (seismic) or Pa/count (infrasound) at ncalper.
    sens = None
    if ncalib and ncalib > 0:
        sens = (1.0 / ncalib) if infra else (1e9 / ncalib)
        if calratio and calratio > 0:
            sens /= calratio

    paz_blocks = [b for b in blocks if b['type'] == 'paz']
    fap_blocks = [b for b in blocks if b['type'] == 'fap']

    if paz_blocks and sens:
        # Combine multiple paz stages into one (A0 multiplied, roots pooled)
        a0 = 1.0
        poles, zeros = [], []
        for b in paz_blocks:
            a0 *= b['a0']
            poles.extend(b['poles'])
            zeros.extend(b['zeros'])
        # CSS: ncalib at ncalper sets the absolute scale; the file supplies
        # only the SHAPE.  So normalize |A0·H(fnorm)| = 1 here instead of
        # trusting the file's A0 — IDC files carry a unit-normalizing A0,
        # but SeaTools-style STPZ files carry the total gain (A0 × sensitivity),
        # which applied on top of ncalib double-counts the gain (e.g. a GS-21
        # STPZ file: ×8.6e10).  File A0 is kept only if H(fnorm) is degenerate.
        s_n = 2j * np.pi * fnorm
        h_n = abs(np.prod([s_n - z for z in zeros])
                  / np.prod([s_n - p for p in poles]))
        if np.isfinite(h_n) and h_n > 0:
            a0 = 1.0 / h_n
        stage = PolesZerosResponseStage(
            stage_sequence_number=1,
            stage_gain=sens,
            stage_gain_frequency=fnorm,
            input_units=input_units,
            output_units='COUNTS',
            pz_transfer_function_type='LAPLACE (RADIANS/SECOND)',
            normalization_frequency=fnorm,
            zeros=zeros,
            poles=poles,
            normalization_factor=a0,
        )
        sensitivity = InstrumentSensitivity(
            value=sens, frequency=fnorm,
            input_units=input_units, output_units='COUNTS')
        return Response(instrument_sensitivity=sensitivity,
                        response_stages=[stage])

    if fap_blocks:
        b = fap_blocks[0]
        freqs = np.asarray(b['freqs'], dtype=float)
        amps  = np.asarray(b['amps'],  dtype=float)
        if len(freqs) < 2:
            return None
        # fap amplitudes are typically the absolute response (counts per
        # nm or Pa).  Normalize the list at fnorm; derive the overall
        # sensitivity from ncalib when available, else from the list itself.
        amp_at_f = float(np.interp(fnorm, freqs, amps))
        if sens is None:
            if amp_at_f <= 0:
                return None
            sens = amp_at_f if infra else amp_at_f * 1e9   # counts/SI-unit
        norm = amp_at_f if amp_at_f > 0 else 1.0
        elements = [
            ResponseListElement(frequency=float(f),
                                amplitude=float(a) / norm,
                                phase=float(p))
            for f, a, p in zip(b['freqs'], b['amps'], b['phases'])]
        stage = ResponseListResponseStage(
            stage_sequence_number=1,
            stage_gain=sens,
            stage_gain_frequency=fnorm,
            input_units=input_units,
            output_units='COUNTS',
            response_list_elements=elements,
        )
        sensitivity = InstrumentSensitivity(
            value=sens, frequency=fnorm,
            input_units=input_units, output_units='COUNTS')
        return Response(instrument_sensitivity=sensitivity,
                        response_stages=[stage])

    return None


# ── Inventory assembly from CSS tables ─────────────────────────────────────────

_CSS_NULL_ENDTIME = 9999999999.0


def inventory_from_css(db, net_lookup: dict | None = None):
    """
    Build an ObsPy Inventory from the sensor + instrument + site tables.
    Only sensor epochs whose instrument response file exists and parses
    are included.  Sensor time/endtime map to channel epochs strictly.
    """
    from obspy import UTCDateTime
    from obspy.core.inventory import Inventory, Network, Station, Channel

    net_lookup = net_lookup or {}
    try:
        sensors     = db.get_all_sensors()
        instruments = {int(r['inid']): r for r in db.get_all_instruments()
                       if r.get('inid') is not None}
    except Exception as exc:
        print(f"  css_response: table read failed: {exc}")
        return None
    if not sensors or not instruments:
        return None

    resp_cache = {}   # path → blocks (or None on failure)
    stations   = {}   # (net, sta) → {'site': row|None, 'channels': [...]}
    n_resp = 0

    for sen in sensors:
        sta  = (sen.get('sta') or '').strip()
        chan = (sen.get('chan') or '').strip()
        try:
            inid = int(sen.get('inid'))
        except (TypeError, ValueError):
            continue
        inst = instruments.get(inid)
        if inst is None:
            _dbg(1, f"css_response: {sta}.{chan} sensor inid={inid} "
                    "has no instrument row")
            continue

        d, f = (inst.get('dir') or '-').strip(), (inst.get('dfile') or '-').strip()
        if not f or f == '-':
            continue
        path = os.path.join(d, f) if d and d != '-' else f
        path = os.path.expanduser(path)
        if not os.path.exists(path):
            print(f"  css_response: {sta}.{chan} response file not found: {path}")
            continue

        if path not in resp_cache:
            try:
                resp_cache[path] = parse_css_response_file(path)
            except Exception as exc:
                print(f"  css_response: cannot parse {path}: {exc}")
                resp_cache[path] = None
        blocks = resp_cache[path]
        if not blocks:
            continue

        resp = build_response(
            blocks,
            float(inst.get('ncalib') or -1.0),
            float(inst.get('ncalper') or -1.0),
            chan,
            float(sen.get('calratio') or 1.0),
        )
        if resp is None:
            print(f"  css_response: {sta}.{chan} unusable response "
                  f"(rsptype={inst.get('rsptype')}, ncalib={inst.get('ncalib')})")
            continue

        t0 = float(sen.get('time') or 0.0)
        t1 = float(sen.get('endtime') or _CSS_NULL_ENDTIME)
        net = net_lookup.get(sta, '')
        key = (net, sta)
        if key not in stations:
            site = None
            try:
                site = db.get_site(sta, t0)
            except Exception:
                pass
            stations[key] = {'site': site, 'channels': []}

        # Co-located sensors are stored loc-packed (BHZ00) — split back
        from ..datasources.wfdisc_source import split_chan_loc
        _code, _loc = split_chan_loc(chan)
        ch = Channel(
            code=_code, location_code=_loc,
            latitude=float((stations[key]['site'] or {}).get('lat') or 0.0),
            longitude=float((stations[key]['site'] or {}).get('lon') or 0.0),
            elevation=float((stations[key]['site'] or {}).get('elev') or 0.0) * 1000.0,
            depth=0.0,
            sample_rate=float(inst.get('samprate') or 0.0) or None,
            start_date=UTCDateTime(t0),
            end_date=(UTCDateTime(t1) if t1 < _CSS_NULL_ENDTIME else None),
            response=resp,
        )
        stations[key]['channels'].append(ch)
        n_resp += 1

    if not n_resp:
        return None

    nets = {}
    for (net, sta), info in stations.items():
        if not info['channels']:
            continue
        site = info['site'] or {}
        st_obj = Station(
            code=sta,
            latitude=float(site.get('lat') or 0.0),
            longitude=float(site.get('lon') or 0.0),
            elevation=float(site.get('elev') or 0.0) * 1000.0,
            channels=info['channels'],
        )
        nets.setdefault(net, []).append(st_obj)

    networks = [Network(code=net, stations=stas)
                for net, stas in nets.items()]
    print(f"  css_response: built {n_resp} channel response(s) from "
          f"instrument table ({len(resp_cache)} response file(s))")
    return Inventory(networks=networks, source='GWV CSS instrument tables')


def merge_css_responses(db) -> int:
    """
    Build an Inventory from the CSS tables and merge it into the session
    inventory (_st._inventory[0]).  Returns the number of channel epochs
    contributed.  Network codes are taken from loaded traces when possible.
    """
    from .. import state as _st
    from ..dsp import merge_inventory

    net_lookup = {}
    for tr in _st.state.get('unique_traces', []):
        if tr.stats.station and tr.stats.station not in net_lookup:
            net_lookup[tr.stats.station] = tr.stats.network or ''

    inv = inventory_from_css(db, net_lookup=net_lookup)
    if inv is None:
        return 0
    n = sum(len(s.channels) for net in inv for s in net)
    _st._inventory[0] = merge_inventory(_st._inventory[0], inv)
    try:
        _mm = check_wfdisc_calib(db)
        if _mm:
            print(f"  css_response: WARNING — {len(_mm)} sensor epoch(s) where "
                  "wfdisc.calib disagrees with ncalib × calratio.  "
                  "Analyze → Check CSS Calibration… to review.")
    except Exception as exc:
        print(f"  css_response: calib check failed: {exc}")
    return n


# ── wfdisc.calib consistency check ─────────────────────────────────────────────

def _implied_calib(resp, period: float, infra: bool) -> float | None:
    """Calibration (nm/count seismic, Pa/count infrasound) implied by *resp*
    at *period* seconds — what wfdisc.calib should read at that calper."""
    if not period or period <= 0:
        return None
    try:
        h = resp.get_evalresp_response_for_frequencies(
            [1.0 / period], output='DEF' if infra else 'DISP')
        amp = float(abs(h[0]))
    except Exception:
        return None
    if amp <= 0:
        return None
    return (1.0 / amp) if infra else (1e9 / amp)


def check_wfdisc_calib(db, tol: float = 0.02,
                       stats: dict | None = None) -> list[dict]:
    """
    Compare every calibrated wfdisc row with the calibration implied by the
    sensor + instrument tables (ncalib × calratio, carried to the row's
    calper through the response shape).  Rows with calib <= 0 or exactly
    1.0 (uncalibrated placeholder) are skipped.

    Returns one dict per sensor epoch that has at least one mismatching row
    (|calib / tables − 1| > tol).  'consistent' is True when all rows in the
    epoch agree with each other, so a single new calratio can fix it.

    If *stats* is given it is filled with 'checked' (rows actually
    compared) and 'skipped' (rows with calib <= 0 or the 1.0 placeholder),
    so callers can tell "all agree" from "nothing to compare".
    """
    out = []
    n_checked = n_skipped = 0
    if stats is not None:
        stats.update(checked=0, skipped=0)
    try:
        sensors     = db.get_all_sensors()
        instruments = {int(r['inid']): r for r in db.get_all_instruments()
                       if r.get('inid') is not None}
    except Exception as exc:
        print(f"  css_response: calib check — table read failed: {exc}")
        return out

    resp_cache = {}
    for sen in sensors or []:
        sta  = (sen.get('sta') or '').strip()
        chan = (sen.get('chan') or '').strip()
        try:
            inst = instruments.get(int(sen.get('inid')))
        except (TypeError, ValueError):
            continue
        if inst is None:
            continue
        d, f = (inst.get('dir') or '-').strip(), (inst.get('dfile') or '-').strip()
        if not f or f == '-':
            continue
        path = os.path.expanduser(os.path.join(d, f) if d and d != '-' else f)
        if path not in resp_cache:
            try:
                resp_cache[path] = (parse_css_response_file(path)
                                    if os.path.exists(path) else None)
            except Exception:
                resp_cache[path] = None
        blocks = resp_cache[path]
        if not blocks:
            continue
        ncalib   = float(inst.get('ncalib') or -1.0)
        ncalper  = float(inst.get('ncalper') or -1.0)
        calratio = float(sen.get('calratio') or 1.0)
        resp = build_response(blocks, ncalib, ncalper, chan, calratio)
        if resp is None:
            continue
        infra = _is_infrasound_chan(chan)

        t0 = float(sen.get('time') or 0.0)
        t1 = float(sen.get('endtime') or _CSS_NULL_ENDTIME)
        try:
            rows = db.get_wfdisc_rows(sta=sta, chan=chan, t0=t0, t1=t1)
        except Exception:
            continue

        ratios, calibs, n_rows = [], [], 0
        tables_ref = None
        for r in rows:
            try:
                calib  = float(r.get('calib') or -1.0)
                calper = float(r.get('calper') or -1.0)
                rt     = float(r.get('time') or 0.0)
            except (TypeError, ValueError):
                continue
            if not (t0 <= rt < t1):
                continue
            if calib <= 0 or calib == 1.0:
                n_skipped += 1
                continue
            per = calper if calper > 0 else (ncalper if ncalper > 0 else 1.0)
            implied = _implied_calib(resp, per, infra)
            if implied is None:
                continue
            n_rows += 1
            n_checked += 1
            if tables_ref is None:
                tables_ref = implied
            ratios.append(calib / implied)
            calibs.append(calib)

        bad = [x for x in ratios if abs(x - 1.0) > tol]
        if not bad:
            continue
        rmin, rmax = min(ratios), max(ratios)
        med = float(np.median(ratios))
        out.append({
            'sta': sta, 'chan': chan,
            'sensor_time': float(sen.get('time') or 0.0),
            'inid': int(sen.get('inid')),
            'ncalib': ncalib, 'ncalper': ncalper, 'calratio': calratio,
            'tables_calib': tables_ref,
            'calib_min': min(calibs), 'calib_max': max(calibs),
            'ratio_min': rmin, 'ratio_max': rmax,
            'n_rows': n_rows, 'n_mismatch': len(bad),
            'consistent': (rmax / rmin - 1.0) <= tol,
            'new_calratio': calratio * med,
        })
    if stats is not None:
        stats.update(checked=n_checked, skipped=n_skipped)
    return out


def refresh_css_responses(db, only: set | None = None) -> int:
    """
    Rebuild CSS responses and REPLACE them in the session inventory for the
    sensor epochs in *only* ({(sta, chan, sensor_time), …}; None = all CSS
    epochs).  merge_inventory keeps existing epochs, so after a calratio
    change the response must be swapped in place.  Returns the count replaced.
    """
    from .. import state as _st
    from ..dsp import merge_inventory

    net_lookup = {}
    for tr in _st.state.get('unique_traces', []):
        if tr.stats.station and tr.stats.station not in net_lookup:
            net_lookup[tr.stats.station] = tr.stats.network or ''
    inv = inventory_from_css(db, net_lookup=net_lookup)
    if inv is None:
        return 0
    base = _st._inventory[0]
    if base is None:
        _st._inventory[0] = inv
        return sum(len(s.channels) for n in inv for s in n)

    want = None
    if only is not None:
        want = {(sta, chan, round(float(t), 3)) for sta, chan, t in only}

    idx = {}
    for n in base:
        for s in n:
            for c in s.channels:
                idx[(n.code, s.code, c.location_code or '', c.code,
                     str(c.start_date), str(c.end_date))] = c
    n_rep = 0
    for n in inv:
        for s in n:
            for c in s.channels:
                if want is not None and (s.code, c.code,
                        round(float(c.start_date.timestamp), 3)) not in want:
                    continue
                old = idx.get((n.code, s.code, c.location_code or '', c.code,
                               str(c.start_date), str(c.end_date)))
                if old is not None:
                    old.response = c.response
                    n_rep += 1
    _st._inventory[0] = merge_inventory(base, inv)
    return n_rep
