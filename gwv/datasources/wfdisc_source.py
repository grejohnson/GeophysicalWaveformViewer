# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
datasources/wfdisc_source.py — CSS wfdisc flat-file data source.

Reads a CSS 3.0 wfdisc text file and loads the waveforms it references.
The wfdisc may point to SAC files (datatype='sac') or raw binary (.w) files.
"""

from gwv.constants import dbg as _dbg
import os
from obspy import Stream, Trace, UTCDateTime
from obspy import read as obspy_read
import numpy as np
from .base import DataSource


# CSS wfdisc column offsets for the LEFT-anchored fields only.
# wfid and downstream use a dynamic parser (_parse_wfdisc_line) that
# tolerates non-standard integer widths (i9/i10 vs the spec's i8).
_WFDISC_LEFT = {
    'sta':  ( 0,  6),
    'chan':  ( 7, 15),
    'time': (16, 33),
}


class WfDiscDataSource(DataSource):
    name        = "wfdisc"
    extensions  = [".wfdisc"]
    description = "CSS wfdisc flat files"

    def can_read(self, path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        return ext == ".wfdisc"

    def read(self, path: str, **kwargs) -> Stream:
        """
        Parse a wfdisc flat file and load all referenced waveforms.
        For SAC datatype: reads the SAC file directly via ObsPy.
        For MiniSEED datatype: reads once per unique file path.
        For binary datatypes: reads raw samples with correct byte order.
        """
        from collections import defaultdict

        rows  = _parse_wfdisc(path)
        wfdir = os.path.dirname(os.path.abspath(path))
        st    = Stream()

        # Group rows by resolved wf_path so each file is loaded only once.
        path_to_rows: dict = defaultdict(list)
        for row in rows:
            dfile  = row['dfile'].strip()
            wf_dir = row['dir'].strip() or wfdir
            if not os.path.isabs(wf_dir):
                wf_dir = os.path.join(wfdir, wf_dir)
            wf_path = os.path.join(wf_dir, dfile)
            if not os.path.exists(wf_path):
                # dir field often points to the machine the wfdisc was written
                # on — fall back to dfile next to the wfdisc file itself.
                local = os.path.join(wfdir, dfile)
                if os.path.exists(local):
                    wf_path = local
                else:
                    print(f"  wfdisc: waveform file not found: {wf_path} "
                          f"(also tried {local})")
                    continue
            path_to_rows[wf_path].append(row)

        for wf_path, file_rows in path_to_rows.items():
            try:
                datatype = file_rows[0]['datatype'].strip().lower()
                loaded   = None

                # Always try SAC first — many wfdisc files label binary SAC
                # files as t4/s4 (foff=632 is the SAC header size).
                try:
                    loaded = obspy_read(wf_path, format='SAC')
                except Exception as e:
                    _dbg(1, f"datasources.wfdisc_source.read swallowed: {e}")

                if loaded is None:
                    # 'sd' = Steim-compressed MiniSEED (Antelope miniseed2db)
                    if datatype in ('ms', 'mseed', 'sd'):
                        loaded = obspy_read(wf_path, format='MSEED')
                    elif datatype.lower().rstrip() in ('sac', 'sa', 's'):
                        loaded = obspy_read(wf_path)
                    else:
                        # Binary: each row = one channel at a byte offset
                        for row in file_rows:
                            tr = _read_binary(row, wf_path, datatype)
                            if tr:
                                tr._actual_wf_path = wf_path
                                st.append(tr)
                        continue

                if loaded is not None:
                    for tr in loaded.traces:
                        tr._actual_wf_path = wf_path
                    st.extend(loaded.traces)

            except Exception as e:
                print(f"  wfdisc: skip {wf_path}: {e}")

        return st

    def get_time_range(self, path: str) -> tuple:
        rows = _parse_wfdisc(path)
        if not rows:
            raise ValueError(f"Empty wfdisc: {path}")
        t0 = min(UTCDateTime(r['time'])    for r in rows)
        t1 = max(UTCDateTime(r['endtime']) for r in rows)
        return t0, t1

    def get_stations(self, path: str) -> list:
        rows = _parse_wfdisc(path)
        seen = set()
        result = []
        for r in rows:
            key = (r.get('net', ''), r['sta'], r['chan'])
            if key not in seen:
                seen.add(key)
                result.append(key)
        return result


# ── Helpers ────────────────────────────────────────────────────────────────────

def split_chan_loc(chan: str) -> tuple[str, str]:
    """
    Split a loc-code-packed CSS chan field into (channel, location).

    CSS wfdisc has no location-code column, so when two locs of the same
    sta/chan are loaded (e.g. IU.TEIG.00.BHZ vs IU.TEIG.10.BHZ) GWV
    disambiguates the rows by packing the loc into the 8-char chan field:
    'BHZ00' → ('BHZ', '00').  Antelope's underscore convention
    ('BHZ_00', from miniseed2db) is accepted on read as well.
    Plain chans pass through unchanged: 'BHZ' → ('BHZ', '').

    THE one rule, used both ways (CSS rows and glued channel names in
    waveform files): a known SEED code (constants.ACCEPTED_CHANNELS) plus a
    1–2 character alphanumeric location — BHZ00, BHZ1, BDFH5 (IMS) — or a
    2-character CSS code plus a 2-character location (BZ00).
    """
    c = (chan or '').strip()
    if '_' in c:                      # Antelope: BHZ_00
        base, _, suf = c.partition('_')
        if base and 1 <= len(suf) <= 2 and suf.isalnum():
            return base, suf
    from ..constants import ACCEPTED_CHANNELS
    u = c.upper()
    if u in ACCEPTED_CHANNELS:
        return c, ''
    if 4 <= len(c) <= 5 and u[:3] in ACCEPTED_CHANNELS and c[3:].isalnum():
        return c[:3], c[3:]           # BHZ00, BHZ1, BDFH5
    if len(c) == 4 and u[:2] in ACCEPTED_CHANNELS and c[2:].isalnum():
        return c[:2], c[2:]           # BZ00
    return c, ''


_PACK_WARNED = set()


def pack_chan_loc(chan: str, loc: str) -> str:
    """CSS chan for a channel whose station has several locations: chan +
    loc ('BHZ' + '00' → 'BHZ00') — but ONLY when split_chan_loc() turns it
    back into exactly (chan, loc), so packing and unpacking can never
    disagree.  Unknown channel codes use Antelope's underscore form instead
    ('XYZ' + '00' → 'XYZ_00'), which split_chan_loc accepts for any base.
    If neither fits (non-alphanumeric location, > 8 characters) the plain
    chan is returned with a warning: those co-located sensors then share a
    CSS key and only one of them is saved."""
    chan = (chan or '').strip()
    loc = (loc or '').strip()
    if not loc:
        return chan
    for packed in (chan + loc, f"{chan}_{loc}"):
        if len(packed) <= 8 and split_chan_loc(packed) == (chan, loc):
            return packed
    if (chan, loc) not in _PACK_WARNED:
        _PACK_WARNED.add((chan, loc))
        print(f"  WARNING: location '{loc}' cannot be stored with channel "
              f"'{chan}' in CSS — co-located {chan} sensors share one row, "
              f"so only ONE of them will be saved in the project")
    return chan


def canonicalize_trace_id(tr):
    """Apply GWV's channel rule to *tr* IN PLACE: a location glued onto the
    channel (BHE00, BDFH5) moves to stats.location (same rule as the CSS
    chan unpacking, split_chan_loc) — never dropped — and known codes are
    normalized.  The file's own location wins if it disagrees.  Used at
    load time AND on every later re-read of the same file (ensure_cached),
    so both see the same NET.STA.LOC.CHAN.

    Returns (keep, nonstandard, message): keep=False for a blank channel
    (unusable); nonstandard=True for an unknown code kept as-is; message is
    a log line or None."""
    from ..constants import normalize_channel
    sta = str(tr.stats.station or '').strip()
    raw = str(tr.stats.channel or '').strip()
    base, suf = split_chan_loc(raw)
    if suf:
        canon = normalize_channel(base) or base
    else:
        canon = normalize_channel(raw)
        suf = raw[len(canon):] if canon and len(raw) > len(canon) else ''
    if canon is None:
        if not raw:
            return False, False, None
        return True, True, f"  non-standard channel loaded as-is: {sta}.{raw}"
    if canon == raw:
        return True, False, None
    loc0 = (tr.stats.location or '').strip()
    if suf and not loc0:
        tr.stats.location = suf
        msg = f"  channel normalized: {sta}.{raw} → {canon}, location {suf}"
    elif suf and loc0 != suf:
        msg = (f"  WARNING {sta}.{raw}: channel suffix '{suf}' differs from "
               f"the file's location '{loc0}' — keeping location '{loc0}'")
    else:
        msg = f"  channel normalized: {sta}.{raw} → {canon}"
    tr.stats.channel = canon
    return True, False, msg


def _find_instype_pos(line: str) -> int:
    """
    Locate the start of the instype field in a wfdisc line.

    The standard position is 134, but some writers use wider integer fields
    (i9 for wfid, i9 for both wfid and chanid, etc.) shifting everything
    right.  We scan from position 130 to 150 for the first space followed
    by an alphabetic character or '-', which marks the instype field.
    All characters inside calper are digits, '-', or '.' — no alphabetic —
    so the first space+alpha hit reliably marks instype.
    """
    for pos in range(130, min(150, len(line) - 1)):
        if line[pos] == ' ':
            nxt = line[pos + 1]
            if nxt.isalpha() or nxt == '-':
                return pos + 1
    return 134  # fallback to CSS 3.0 standard


def _parse_wfdisc_line(line: str) -> dict | None:
    """
    Parse one wfdisc line, tolerating non-standard field widths.

    Strategy
    --------
    Left anchor  : sta[0:6], chan[7:15], time[16:33]  — always fixed.
    Middle       : split() on line[34:instype_pos] for wfid..calper.
    String block : fixed widths from instype_pos forward:
                   instype(6) sep segtype(1) sep datatype(2) sep clip(1)
                   sep dir(64) sep dfile(32) sep foff(10) [sep commid(8)].
    """
    n = len(line)
    if n < 50:
        return None

    row: dict = {}
    row['sta']  = line[0:6].strip()
    row['chan']  = line[7:15].strip()
    t_raw = line[16:33].strip()
    row['time'] = float(t_raw) if t_raw else 0.0

    ipos = _find_instype_pos(line)

    # Numeric middle: wfid chanid jdate endtime nsamp samprate calib calper
    tokens = line[34:ipos].split()
    if len(tokens) >= 8:
        row['wfid']     = tokens[0]          # string; coerced later by import
        row['chanid']   = tokens[1]
        row['jdate']    = tokens[2]
        row['endtime']  = float(tokens[3])
        row['nsamp']    = int(tokens[4])
        row['samprate'] = float(tokens[5])
        row['calib']    = float(tokens[6])
        row['calper']   = tokens[7]          # keep as string; coerced later
    else:
        return None                          # malformed line

    # String block from ipos
    row['instype']  = line[ipos     : ipos + 6].strip()
    row['segtype']  = line[ipos + 7 : ipos + 8].strip()
    row['datatype'] = line[ipos + 9 : ipos + 11].strip()
    row['clip']     = line[ipos + 12: ipos + 13].strip()
    dir_s           = ipos + 14
    row['dir']      = line[dir_s    : dir_s + 64].strip()
    dfile_s         = dir_s + 65
    row['dfile']    = line[dfile_s  : dfile_s + 32].strip()
    foff_s          = dfile_s + 33
    foff_raw        = line[foff_s   : foff_s + 10].strip() if foff_s < n else ''
    row['foff']     = int(foff_raw) if foff_raw.lstrip('-').isdigit() else 0
    commid_s        = foff_s + 11
    row['commid']   = line[commid_s : commid_s + 9].strip() if commid_s < n else '-1'

    row['net'] = ''
    return row


def _parse_wfdisc(path: str) -> list[dict]:
    """Parse a CSS wfdisc flat file into a list of row dicts."""
    rows = []
    with open(path, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            try:
                row = _parse_wfdisc_line(line)
                if row and row.get('sta'):
                    rows.append(row)
            except Exception:
                continue
    return rows


def _read_binary(row: dict, path: str, datatype: str) -> 'Trace | None':
    """Read a raw binary wfdisc waveform file."""
    # CSS 3.0: s* = big-endian (Sun), i* = little-endian integer,
    # t* = big-endian IEEE float, s3 = 3-byte big-endian.
    # The spec defines f4 as VAX F-float, but in practice modern CSS
    # data written as f4 is little-endian IEEE (ObsPy CSS reader and
    # Antelope both treat it that way).
    _dtype_map = {
        's4': ('>i4', 4),
        'i4': ('<i4', 4),
        's2': ('>i2', 2),
        'i2': ('<i2', 2),
        't4': ('>f4', 4),
        'f4': ('<f4', 4),  # little-endian IEEE in practice
        't8': ('>f8', 8),
        'f8': ('<f8', 8),
        's3': (None, 3),   # 3-byte big-endian signed — decoded below
    }
    if datatype not in _dtype_map:
        return None
    np_dtype, nbytes = _dtype_map[datatype]
    nsamp = row['nsamp']
    foff  = row['foff']
    try:
        with open(path, 'rb') as f:
            f.seek(foff)
            raw = f.read(nsamp * nbytes)
        if datatype == 's3':
            b = np.frombuffer(raw, dtype=np.uint8)
            b = b[:(len(b) // 3) * 3].reshape(-1, 3).astype(np.int64)
            v = (b[:, 0] << 16) | (b[:, 1] << 8) | b[:, 2]
            v[v >= (1 << 23)] -= (1 << 24)
            data = v.astype(np.float64)
        else:
            data = np.frombuffer(raw, dtype=np.dtype(np_dtype)) \
                     .astype(np.float64)
        # NOTE: wfdisc.calib is deliberately NOT applied — SAC and
        # MiniSEED paths deliver counts, and response removal (incl.
        # CSS instrument/ncalib responses) assumes counts in.  Applying
        # calib here double-calibrated every downstream amplitude.
        from obspy import Trace
        tr = Trace(data=data)
        tr.stats.station  = row['sta']
        _chan, _loc = split_chan_loc(row['chan'])
        tr.stats.channel  = _chan
        if _loc:
            tr.stats.location = _loc
        tr.stats.sampling_rate = float(row['samprate'])
        tr.stats.starttime = UTCDateTime(float(row['time']))
        return tr
    except Exception:
        return None


def write_wfdisc_from_rows(rows: list, path: str):
    """
    Write a CSS 3.0 wfdisc flat file from a list of row dicts (as returned by
    GWVDatabase.get_wfdisc_rows).  Produces standard-width lines (ipos=134)
    that are readable by both _parse_wfdisc and external CSS tools.
    """
    def _g(row, key, default=''):
        return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)

    def _f(v, default):
        try:    return float(v) if v not in (None, '', '-1') else default
        except: return default

    def _i(v, default):
        try:    return int(v) if v not in (None, '') else default
        except: return default

    lines = []
    for row in rows:
        sta      = str(_g(row, 'sta',  '-'))[:6]
        chan     = str(_g(row, 'chan', '-'))[:8]
        time_    = _f(_g(row, 'time',     0),   0.0)
        wfid     = _i(_g(row, 'wfid',    -1),  -1)
        chanid   = _i(_g(row, 'chanid',  -1),  -1)
        jdate_v  = _g(row, 'jdate', -1)
        if not jdate_v or _i(jdate_v, -1) <= 0:
            try:
                from obspy import UTCDateTime
                jdate_v = int(UTCDateTime(time_).strftime('%Y%j'))
            except Exception:
                jdate_v = -1
        jdate    = _i(jdate_v, -1)
        endtime  = _f(_g(row, 'endtime', -1),  -1.0)
        nsamp    = _i(_g(row, 'nsamp',   -1),  -1)
        samprate = _f(_g(row, 'samprate',-1),  -1.0)
        calib    = _f(_g(row, 'calib',   1.0),  1.0)
        calper   = _f(_g(row, 'calper', -1.0), -1.0)
        instype  = str(_g(row, 'instype', '-'))[:6]
        segtype  = str(_g(row, 'segtype', 'o'))[:1] or 'o'
        datatype = str(_g(row, 'datatype', '-'))[:2]
        clip     = str(_g(row, 'clip', 'n'))[:1] or 'n'
        dir_     = str(_g(row, 'dir',  '-'))[:64]
        dfile    = str(_g(row, 'dfile', '-'))[:32]
        foff     = _i(_g(row, 'foff', 0), 0)
        commid   = _i(_g(row, 'commid', -1), -1)

        # Standard CSS 3.0 widths — instype lands at column 134
        line = (
            f"{sta:<6s} "
            f"{chan:<8s} "
            f"{time_:17.5f} "
            f"{wfid:8d} "
            f"{chanid:8d} "
            f"{jdate:8d} "
            f"{endtime:17.5f} "
            f"{nsamp:8d} "
            f"{samprate:11.7f} "
            f"{calib:16.6f} "
            f"{calper:16.6f} "
            f"{instype:<6s} "
            f"{segtype:<1s} "
            f"{datatype:<2s} "
            f"{clip:<1s} "
            f"{dir_:<64s} "
            f"{dfile:<32s} "
            f"{foff:10d} "
            f"{commid:8d}"
        )
        lines.append(line)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w') as f:
        f.write('\n'.join(lines) + '\n')


def write_wfdisc(stream: Stream, output_dir: str,
                 wfdisc_path: str, datatype: str = 'sac'):
    """
    Write a wfdisc flat file pointing to SAC files in *output_dir*.
    Each trace in *stream* is written as a SAC file; the wfdisc row
    points to it with datatype='sac'.
    """
    import os

    os.makedirs(output_dir, exist_ok=True)
    lines = []
    # Pack loc into chan only where a sta/chan has several locs (project
    # convention; split back by split_chan_loc) — else the rows collide
    _locs = {}
    for tr in stream:
        _locs.setdefault((tr.stats.station, tr.stats.channel), set()).add(
            (tr.stats.location or '').strip())

    for tr in stream:
        _loc = (tr.stats.location or '').strip()
        _chan = tr.stats.channel
        if _loc and len(_locs[(tr.stats.station, _chan)]) > 1:
            _chan = pack_chan_loc(_chan, _loc)
        # Full identity in the name (project convention
        # NET.STA.CHANLOC.YYJJJHHMMSS.sac, ≤ 32 chars for the CSS dfile
        # field): without net/loc, IU.COLA.00.BHZ and .10.BHZ wrote the
        # same file and the second overwrote the first.
        start_s  = tr.stats.starttime.strftime('%y%j%H%M%S')
        _parts   = [p for p in ((tr.stats.network or '').strip(), tr.stats.station,
                                f"{tr.stats.channel}{(tr.stats.location or '').strip()}") if p]
        fname    = f"{'.'.join(_parts)}.{start_s}.sac"
        if len(fname) > 32:   # exotic long sta/chan — drop separators
            fname = f"{''.join(_parts)}.{start_s}.sac"
        fpath    = os.path.join(output_dir, fname)
        tr.write(fpath, format="SAC")

        t0  = tr.stats.starttime.timestamp
        t1  = tr.stats.endtime.timestamp
        ns  = tr.stats.npts
        sr  = tr.stats.sampling_rate

        # Build fixed-width CSS 3.0 wfdisc line
        _dir = os.path.abspath(output_dir)
        line = (
            f"{tr.stats.station:<6s} "       # sta      6
            f"{_chan:<8s} "                  # chan     8 (loc packed on conflict)
            f"{t0:17.5f} "                   # time   17
            f"{-1:8d} "                      # wfid    8
            f"{-1:8d} "                      # chanid  8
            f"{int(tr.stats.starttime.strftime('%Y%j')):8d} " # jdate 8
            f"{t1:17.5f} "                   # endtime 17
            f"{ns:8d} "                      # nsamp   8
            f"{sr:11.7f} "                   # samprate 11
            f"{'1.0':>16s} "                 # calib   16
            f"{'-1.0':>16s} "                # calper  16
            f"{'-':<6s} "                    # instype  6
            f"{'o':<1s} "                    # segtype  1
            f"{'sac':<2s} "                  # datatype 2
            f"{'n':<1s} "                    # clip     1
            f"{_dir:<64s}"                   # dir     64
            f"{fname:<32s}"                  # dfile   32
            f"{0:10d}"                       # foff    10
        )
        lines.append(line)

    with open(wfdisc_path, 'w') as f:
        f.write('\n'.join(lines) + '\n')
