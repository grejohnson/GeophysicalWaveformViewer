# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/sacpz.py — strict IRIS-dialect SACPZ reader → ObsPy Inventory.

Accepts ONLY the IRIS/EarthScope-emitted SACPZ dialect: a '*'-comment
header block carrying NETWORK/STATION/CHANNEL/START/SENSITIVITY/A0,
followed by ZEROS / POLES / CONSTANT.  Anything else is rejected with a
detailed, line-numbered explanation of exactly what is missing or
inconsistent — never a silent guess.  Multiple channel blocks per file
are supported (concatenated SACPZ, as EarthScope ships them).

Conventions honored:
  * SAC pads unlisted zeros/poles with 0+0j — we do the same, noted.
  * CONSTANT must equal A0 x SENSITIVITY within 1%; a mismatch names
    all three numbers instead of trusting one of them.
  * The INPUT UNIT header describes the pole-zero in the file and is the
    stage input unit.  IRIS SACPZ converts the PZ to displacement (M) but
    quotes SENSITIVITY in the sensor's natural unit (M/S) — that is the
    standard convention, not a clash, and is reported as an FYI note.
"""

import re

import numpy as np
from obspy import UTCDateTime
from obspy.core.inventory import (
    Channel, Inventory, InstrumentSensitivity, Network, Response, Station)
from obspy.core.inventory.response import PolesZerosResponseStage

# Header keys that MUST be present to build a response epoch.
_REQUIRED = ("NETWORK", "STATION", "CHANNEL", "START", "SENSITIVITY", "A0")

# Header/comment lines may start with '*' or '#' (both occur in the wild).
# Numbers may use Fortran 'D' exponents (1.0D+03) — unambiguous, accepted.
_NUM = r"[+-]?[\d.]+(?:[eEdD][+-]?\d+)?"
_HDR_RE  = re.compile(r"^[*#]\s*([A-Z][A-Z0-9 /]*?)\s*(?:\([^)]*\))?\s*:\s*(.*?)\s*$")
_KW_RE   = re.compile(r"^(ZEROS|POLES)\s+(\d+)\s*$", re.IGNORECASE)
_CONST_RE = re.compile(rf"^CONSTANT\s+({_NUM})\s*$", re.IGNORECASE)
_PAIR_RE = re.compile(rf"^\s*({_NUM})\s+({_NUM})\s*$")
# 4-column dialect: real imag real_uncertainty imag_uncertainty.  The
# uncertainties are legitimate but inert — evalresp evaluates the response
# from the values only — so we accept the pair and note the extra columns.
_PAIR4_RE = re.compile(rf"^\s*({_NUM})\s+({_NUM})\s+({_NUM})\s+({_NUM})\s*$")
_VAL_UNIT_RE = re.compile(rf"^({_NUM})\s*(?:\(([^)]+)\))?")


def _num(s):
    """float() accepting Fortran D exponents."""
    return float(s.replace("D", "E").replace("d", "e"))


def _parse_blocks(path):
    """Split the file into per-channel blocks.  A block is the header
    lines plus ZEROS/POLES/CONSTANT sections; CONSTANT (or the next
    header block after a body) closes it."""
    blocks = []
    cur = {"hdr": {}, "zeros": None, "poles": None, "constant": None,
           "zeros_n": None, "poles_n": None,
           "hdr_lines": {}, "body_start": None}
    errors = []
    pnotes = []
    _seen4 = set()   # (kind, kwline) sections already noted for 4 columns

    def _flush(lineno):
        if cur["hdr"] or cur["zeros"] is not None or cur["poles"] is not None:
            blocks.append(dict(cur))
        cur["hdr"] = {}
        cur["hdr_lines"] = {}
        cur["zeros"] = None
        cur["poles"] = None
        cur["constant"] = None
        cur["zeros_n"] = None
        cur["poles_n"] = None
        cur["body_start"] = None

    pending = None   # ("zeros"|"poles", declared_n, collected_list, lineno)
    with open(path, "r", errors="replace") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\n")
            s = line.strip()
            if not s:
                continue
            m = _KW_RE.match(s)
            if m:
                kind, n = m.group(1).lower(), int(m.group(2))
                pending = (kind, n, [], lineno)
                cur[kind] = pending[2]
                cur[kind + "_n"] = n
                if cur["body_start"] is None:
                    cur["body_start"] = lineno
                continue
            m = _CONST_RE.match(s)
            if m:
                cur["constant"] = (_num(m.group(1)), lineno)
                pending = None
                _flush(lineno)
                continue
            if s.startswith(("*", "#")):
                # New header after a body without CONSTANT → block boundary.
                if cur["body_start"] is not None:
                    _flush(lineno)
                pending = None
                hm = _HDR_RE.match(s)
                if hm and hm.group(2):
                    key = hm.group(1).strip().upper()
                    cur["hdr"][key] = hm.group(2).strip()
                    cur["hdr_lines"][key] = lineno
                continue
            m = _PAIR_RE.match(s) or _PAIR4_RE.match(s)
            if m and pending is not None:
                kind, n, lst, kwline = pending
                if len(lst) >= n:
                    errors.append(
                        f"line {lineno}: more {kind.upper()} pairs than the "
                        f"{n} declared on line {kwline} — fix the declared "
                        "count or delete the extra line(s)")
                else:
                    lst.append(complex(_num(m.group(1)), _num(m.group(2))))
                    if m.re is _PAIR4_RE and (kind, kwline) not in _seen4:
                        _seen4.add((kind, kwline))
                        pnotes.append(
                            f"{kind.upper()} section (line {kwline}) has 4 "
                            "columns — accepted; cols 3–4 are real/imaginary "
                            "uncertainties, which are inert (evalresp uses "
                            "the values only)")
                continue
            # Diagnose WHY the line failed — never just "unrecognized".
            toks = s.split()
            kwm  = re.match(r"^(ZEROS|POLES)\s+(\d+)\b", s, re.IGNORECASE)
            if kwm and len(toks) > 2:
                kw = kwm.group(1).upper()
                errors.append(
                    f"line {lineno}: {kw} line carries values after the "
                    f"count — must be '{kw} {kwm.group(2)}' by itself, with "
                    "the real/imaginary pairs on the following lines, one "
                    "pair per line")
                # Open the section anyway so the following pair lines parse
                # and the user sees ONE error instead of a cascade.
                kind, n = kwm.group(1).lower(), int(kwm.group(2))
                pending = (kind, n, [], lineno)
                cur[kind] = pending[2]
                cur[kind + "_n"] = n
                if cur["body_start"] is None:
                    cur["body_start"] = lineno
            elif toks and all(re.fullmatch(_NUM, t) for t in toks):
                if pending is None:
                    errors.append(
                        f"line {lineno}: numeric line {s[:60]!r} outside any "
                        "ZEROS/POLES section — pairs must follow a "
                        "'ZEROS <count>' or 'POLES <count>' line")
                elif len(toks) == 1:
                    errors.append(
                        f"line {lineno}: {pending[0].upper()} entry "
                        f"{s[:60]!r} has only ONE value — each line must be "
                        "'real imaginary'; for a purely real "
                        f"{pending[0][:-1]} add an explicit +0.000000e+00 "
                        "imaginary part")
                else:
                    errors.append(
                        f"line {lineno}: {pending[0].upper()} entry "
                        f"{s[:60]!r} has {len(toks)} values — each line must "
                        "be 'real imaginary', or 4 columns with the "
                        "real/imaginary uncertainties appended")
            else:
                errors.append(
                    f"line {lineno}: unrecognized line {s[:60]!r} — expected "
                    "a '* KEY : value' header, 'ZEROS/POLES <count>', "
                    "'CONSTANT <value>', or a 'real imaginary' pair")
    _flush(-1)
    return blocks, errors, pnotes


def _f(hdr, key, default=None):
    v = hdr.get(key)
    if v is None or v == "":
        return default
    try:
        return _num(v)
    except ValueError:
        return default


def read_sacpz(path):
    """Parse an IRIS-dialect SACPZ file.

    Returns (Inventory, notes) — notes is a list of human-readable
    assumptions made (unit clashes, padded zeros, derived values).
    Raises ValueError with a detailed multi-line reason on ANY
    structural or consistency problem.
    """
    blocks, errors, pnotes = _parse_blocks(path)
    blocks = [b for b in blocks if b["hdr"] or b["zeros"] is not None
              or b["poles"] is not None]
    if not blocks and not errors:
        raise ValueError("Not a SACPZ file: no header block and no "
                         "ZEROS/POLES/CONSTANT sections found.")

    notes = list(pnotes)
    stations = {}     # (net, sta) → list[Channel]
    coords   = {}     # (net, sta) → (lat, lon, elev)

    for bi, b in enumerate(blocks, 1):
        hdr = b["hdr"]
        tag = (f"{hdr.get('NETWORK', '?')}.{hdr.get('STATION', '?')}."
               f"{hdr.get('LOCATION', '')}.{hdr.get('CHANNEL', '?')}")
        where = f"block {bi} ({tag})"

        missing = [k for k in _REQUIRED if not hdr.get(k)]
        if missing:
            errors.append(f"{where}: required header(s) missing: "
                          + ", ".join(missing))
            continue

        # SENSITIVITY / A0 / CONSTANT consistency — never trust silently.
        m = _VAL_UNIT_RE.match(hdr["SENSITIVITY"])
        if not m:
            errors.append(f"{where}: cannot parse SENSITIVITY value from "
                          f"{hdr['SENSITIVITY']!r} "
                          f"(line {b['hdr_lines'].get('SENSITIVITY', '?')})")
            continue
        sens = _num(m.group(1))
        sens_unit = (m.group(2) or "").strip().upper()
        try:
            a0 = _num(hdr["A0"])
        except ValueError:
            errors.append(f"{where}: cannot parse A0 value from "
                          f"{hdr['A0']!r} "
                          f"(line {b['hdr_lines'].get('A0', '?')})")
            continue
        if b["zeros"] is None or b["poles"] is None:
            errors.append(f"{where}: missing "
                          + " and ".join(k.upper() for k in ("zeros", "poles")
                                         if b[k] is None)
                          + " section")
            continue
        if b["constant"] is not None:
            const, cline = b["constant"]
            expect = a0 * sens
            if expect != 0 and abs(const - expect) / abs(expect) > 0.01:
                errors.append(
                    f"{where}: CONSTANT {const:.6e} (line {cline}) does not "
                    f"equal A0 x SENSITIVITY = {a0:.6e} x {sens:.6e} = "
                    f"{expect:.6e} (differs by "
                    f"{abs(const - expect) / abs(expect):.1%}; tolerance 1%) "
                    "— fix the file rather than trusting one of them")
                continue
        else:
            notes.append(f"{tag}: CONSTANT absent — using A0 x SENSITIVITY")

        # Units: INPUT UNIT describes the pole-zero actually in the file and
        # wins.  IRIS/EarthScope SACPZ always converts the PZ to displacement
        # input (extra origin zero, A0 recomputed, INPUT UNIT: M) while
        # quoting SENSITIVITY in the sensor's natural unit (e.g. M/S) —
        # both headers are correct; they describe different things.
        in_unit = (hdr.get("INPUT UNIT") or "").strip().upper()
        if sens_unit and in_unit and sens_unit != in_unit:
            notes.append(f"{tag}: PZ input unit is {in_unit!r}; SENSITIVITY "
                         f"quoted in the sensor's natural unit {sens_unit!r} "
                         "(standard IRIS displacement convention)")
        input_units = in_unit or sens_unit or "M/S"
        if not (sens_unit or in_unit):
            notes.append(f"{tag}: no input unit anywhere — assuming M/S")
        out_unit = (hdr.get("OUTPUT UNIT") or "COUNTS").strip().upper()

        # SAC convention: unlisted pairs are 0+0j.  _parse_blocks errors on
        # OVER-count; pad under-counts here and say so in the notes.
        zeros, poles = list(b["zeros"]), list(b["poles"])
        for kind, lst in (("ZEROS", zeros), ("POLES", poles)):
            declared = b[kind.lower() + "_n"]
            if declared is not None and len(lst) < declared:
                pad = declared - len(lst)
                lst.extend([0j] * pad)
                notes.append(f"{tag}: {kind} declares {declared} but lists "
                             f"{declared - pad} — padded {pad} with 0+0j "
                             "(SAC convention)")
        try:
            t_start = UTCDateTime(hdr["START"])
        except Exception:
            errors.append(f"{where}: cannot parse START time "
                          f"{hdr['START']!r} "
                          f"(line {b['hdr_lines'].get('START', '?')})")
            continue
        t_end = None
        if hdr.get("END"):
            try:
                t_end = UTCDateTime(hdr["END"])
            except Exception:
                errors.append(f"{where}: cannot parse END time {hdr['END']!r}")
                continue

        # Normalization frequency is not part of SACPZ.  A0 is defined so
        # that A0*|H(f_norm)| = 1 — recover f_norm numerically; fall back
        # to 1 Hz (noted) if no crossing is found.
        fs = _f(hdr, "SAMPLE RATE", 100.0)
        f_grid = np.logspace(-4, np.log10(max(fs / 2.0, 1.0)), 2000)
        w = 2j * np.pi * f_grid
        num = np.ones_like(w)
        for z in zeros:
            num *= (w - z)
        den = np.ones_like(w)
        for p in poles:
            den *= (w - p)
        with np.errstate(divide="ignore", invalid="ignore"):
            h = np.abs(a0 * num / den)
        good = np.isfinite(h) & (h > 0)
        if good.any():
            i_best = np.argmin(np.abs(np.log(h[good])))
            f_norm = float(f_grid[good][i_best])
            if abs(np.log(h[good][i_best])) > np.log(1.05):
                notes.append(f"{tag}: A0*|H(f)| never reaches 1 within 5% — "
                             f"normalization frequency set to 1 Hz")
                f_norm = 1.0
        else:
            f_norm = 1.0

        stage = PolesZerosResponseStage(
            stage_sequence_number=1,
            stage_gain=sens,
            stage_gain_frequency=f_norm,
            input_units=input_units,
            output_units=out_unit,
            pz_transfer_function_type="LAPLACE (RADIANS/SECOND)",
            normalization_frequency=f_norm,
            normalization_factor=a0,
            zeros=zeros,
            poles=poles,
        )
        resp = Response(
            instrument_sensitivity=InstrumentSensitivity(
                value=sens, frequency=f_norm,
                input_units=input_units, output_units=out_unit),
            response_stages=[stage],
        )
        lat  = _f(hdr, "LATITUDE",  0.0)
        lon  = _f(hdr, "LONGITUDE", 0.0)
        elev = _f(hdr, "ELEVATION", 0.0)
        dep  = _f(hdr, "DEPTH",     0.0)
        if hdr.get("LATITUDE") is None or hdr.get("LONGITUDE") is None:
            notes.append(f"{tag}: no coordinates in header — stored as 0,0")
        ch = Channel(
            code=hdr["CHANNEL"], location_code=hdr.get("LOCATION", "") or "",
            latitude=lat, longitude=lon, elevation=elev, depth=dep,
            azimuth=_f(hdr, "AZIMUTH"), dip=_f(hdr, "DIP"),
            sample_rate=fs, start_date=t_start, end_date=t_end,
            response=resp,
        )
        key = (hdr["NETWORK"], hdr["STATION"])
        stations.setdefault(key, []).append(ch)
        coords.setdefault(key, (lat, lon, elev))

    if errors:
        raise ValueError(
            f"SACPZ rejected ({len(errors)} problem(s)):\n  "
            + "\n  ".join(errors))
    if not stations:
        raise ValueError("SACPZ rejected: no complete channel blocks found.")

    nets = {}
    for (net, sta), chans in stations.items():
        lat, lon, elev = coords[(net, sta)]
        st_obj = Station(code=sta, latitude=lat, longitude=lon,
                         elevation=elev, channels=chans)
        nets.setdefault(net, []).append(st_obj)
    inv = Inventory(networks=[Network(code=n, stations=s)
                              for n, s in nets.items()],
                    source="GWV sacpz reader")
    return inv, notes
