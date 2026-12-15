# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/css_export.py — CSS 3.0 / KB Core flat-file export (Qt-free).

Writes fixed-width flat files (one space between fields, CD1.1-style
column alignment) readable by SeaTools and other CSS 3.0 / NNSA KB Core
tools.  Numeric field widths follow CSS 3.0; string widths follow the
KB Core schema used by gwv.analysis.kbcore (auth a20, evname a32), and
the NNSA `detection` extension table matches the KB layout.

Each table spec is a list of (column_key, printf_format, NA_value).
'lddate' is always appended as the last column, written as
'YYYY-MM-DD HH:MM:SS' (19 chars).
"""
from datetime import datetime

# Sentinel format for lddate (handled specially in format_row)
_LDDATE_FMT = "%Y-%m-%d %H:%M:%S"

# NA conventions: strings '-', ids -1, floats -999.0 unless CSS says otherwise
TABLE_SPECS = {
    'site': [
        ('sta',     '%-6s',   '-'),
        ('ondate',  '%8d',    -1),
        ('offdate', '%8d',    -1),
        ('lat',     '%9.4f',  -999.0),
        ('lon',     '%9.4f',  -999.0),
        ('elev',    '%9.4f',  -999.0),
        ('staname', '%-50s',  '-'),
        ('statype', '%-4s',   '-'),
        ('refsta',  '%-6s',   '-'),
        ('dnorth',  '%9.4f',  0.0),
        ('deast',   '%9.4f',  0.0),
    ],
    'sitechan': [
        ('sta',     '%-6s',   '-'),
        ('chan',    '%-8s',   '-'),
        ('ondate',  '%8d',    -1),
        ('chanid',  '%8d',    -1),
        ('offdate', '%8d',    -1),
        ('ctype',   '%-4s',   '-'),
        ('edepth',  '%9.4f',  -999.0),
        ('hang',    '%6.1f',  -999.0),
        ('vang',    '%6.1f',  -999.0),
        ('descrip', '%-50s',  '-'),
    ],
    'sensor': [
        ('sta',      '%-6s',   '-'),
        ('chan',     '%-8s',   '-'),
        ('time',     '%17.5f', -9999999999.999),
        ('endtime',  '%17.5f', 9999999999.999),
        ('inid',     '%8d',    -1),
        ('chanid',   '%8d',    -1),
        ('jdate',    '%8d',    -1),
        ('calratio', '%16.6f', 1.0),
        ('calper',   '%16.6f', -1.0),
        ('tshift',   '%6.2f',  0.0),
        ('instant',  '%-1s',   'y'),
    ],
    'instrument': [
        ('inid',     '%8d',    -1),
        ('insname',  '%-50s',  '-'),
        ('instype',  '%-6s',   '-'),
        ('band',     '%-1s',   '-'),
        ('digital',  '%-1s',   '-'),
        ('samprate', '%11.7f', -1.0),
        ('ncalib',   '%16.6f', 0.0),
        ('ncalper',  '%16.6f', 0.0),
        ('dir',      '%-64s',  '-'),
        ('dfile',    '%-32s',  '-'),
        ('rsptype',  '%-6s',   '-'),
    ],
    'wfdisc': [
        ('sta',      '%-6s',   '-'),
        ('chan',     '%-8s',   '-'),
        ('time',     '%17.5f', -9999999999.999),
        ('wfid',     '%8d',    -1),
        ('chanid',   '%8d',    -1),
        ('jdate',    '%8d',    -1),
        ('endtime',  '%17.5f', 9999999999.999),
        ('nsamp',    '%8d',    -1),
        ('samprate', '%11.7f', -1.0),
        ('calib',    '%16.6f', 1.0),
        ('calper',   '%16.6f', -1.0),
        ('instype',  '%-6s',   '-'),
        ('segtype',  '%-1s',   '-'),
        ('datatype', '%-2s',   '-'),
        ('clip',     '%-1s',   '-'),
        ('dir',      '%-64s',  '-'),
        ('dfile',    '%-32s',  '-'),
        ('foff',     '%10d',   0),
        ('commid',   '%8d',    -1),
    ],
    'wftag': [
        ('tagname', '%-8s', '-'),
        ('tagid',   '%8d',  -1),
        ('wfid',    '%8d',  -1),
    ],
    'origin': [
        ('lat',       '%9.4f',  -999.0),
        ('lon',       '%9.4f',  -999.0),
        ('depth',     '%9.4f',  -999.0),
        ('time',      '%17.5f', -9999999999.999),
        ('orid',      '%8d',    -1),
        ('evid',      '%8d',    -1),
        ('jdate',     '%8d',    -1),
        ('nass',      '%4d',    -1),
        ('ndef',      '%4d',    -1),
        ('ndp',       '%4d',    -1),
        ('grn',       '%8d',    -1),
        ('srn',       '%8d',    -1),
        ('etype',     '%-7s',   '-'),
        ('depdp',     '%9.4f',  -999.0),
        ('dtype',     '%-1s',   '-'),
        ('mb',        '%7.2f',  -999.0),
        ('mbid',      '%8d',    -1),
        ('ms',        '%7.2f',  -999.0),
        ('msid',      '%8d',    -1),
        ('ml',        '%7.2f',  -999.0),
        ('mlid',      '%8d',    -1),
        ('algorithm', '%-15s',  '-'),
        ('auth',      '%-20s',  '-'),
        ('commid',    '%8d',    -1),
    ],
    'origerr': [
        ('orid',   '%8d',    -1),
        ('sxx',    '%15.4f', -1.0),
        ('syy',    '%15.4f', -1.0),
        ('szz',    '%15.4f', -1.0),
        ('stt',    '%15.4f', -1.0),
        ('sxy',    '%15.4f', -1.0),
        ('sxz',    '%15.4f', -1.0),
        ('syz',    '%15.4f', -1.0),
        ('stx',    '%15.4f', -1.0),
        ('sty',    '%15.4f', -1.0),
        ('stz',    '%15.4f', -1.0),
        ('sdobs',  '%9.4f',  -1.0),
        ('smajax', '%9.4f',  -1.0),
        ('sminax', '%9.4f',  -1.0),
        ('strike', '%6.2f',  -1.0),
        ('sdepth', '%9.4f',  -1.0),
        ('stime',  '%8.2f',  -1.0),
        ('conf',   '%5.3f',  0.0),
        ('commid', '%8d',    -1),
    ],
    'event': [
        ('evid',   '%8d',   -1),
        ('evname', '%-32s', '-'),
        ('prefor', '%8d',   -1),
        ('auth',   '%-20s', '-'),
        ('commid', '%8d',   -1),
    ],
    'arrival': [
        ('sta',     '%-6s',   '-'),
        ('time',    '%17.5f', -9999999999.999),
        ('arid',    '%8d',    -1),
        ('jdate',   '%8d',    -1),
        ('stassid', '%8d',    -1),
        ('chanid',  '%8d',    -1),
        ('chan',    '%-8s',   '-'),
        ('iphase',  '%-8s',   '-'),
        ('stype',   '%-1s',   '-'),
        ('deltim',  '%6.3f',  -1.0),
        ('azimuth', '%7.2f',  -1.0),
        ('delaz',   '%7.2f',  -1.0),
        ('slow',    '%7.2f',  -1.0),
        ('delslo',  '%7.2f',  -1.0),
        ('ema',     '%7.2f',  -1.0),
        ('rect',    '%7.3f',  -1.0),
        ('amp',     '%10.1f', -1.0),
        ('per',     '%7.2f',  -1.0),
        ('logat',   '%7.2f',  -999.0),
        ('clip',    '%-1s',   '-'),
        ('fm',      '%-2s',   '-'),
        ('snr',     '%10.2f', -1.0),
        ('qual',    '%-1s',   '-'),
        ('auth',    '%-20s',  '-'),
        ('commid',  '%8d',    -1),
    ],
    'assoc': [
        ('arid',    '%8d',   -1),
        ('orid',    '%8d',   -1),
        ('sta',     '%-6s',  '-'),
        ('phase',   '%-8s',  '-'),
        ('belief',  '%4.2f', -1.0),
        ('delta',   '%8.3f', -1.0),
        ('seaz',    '%7.2f', -999.0),
        ('esaz',    '%7.2f', -999.0),
        ('timeres', '%8.3f', -999.0),
        ('timedef', '%-1s',  '-'),
        ('azres',   '%7.1f', -999.0),
        ('azdef',   '%-1s',  '-'),
        ('slores',  '%7.2f', -999.0),
        ('slodef',  '%-1s',  '-'),
        ('emares',  '%7.1f', -999.0),
        ('wgt',     '%6.3f', -1.0),
        ('vmodel',  '%-15s', '-'),
        ('commid',  '%8d',   -1),
    ],
    # NNSA KB extension: detector/analyst state + filter provenance
    'detection': [
        ('srcid',   '%-64s',  '-'),
        ('tagname', '%-8s',   '-'),
        ('sta',     '%-6s',   '-'),
        ('chan',    '%-8s',   '-'),
        ('time',    '%17.5f', -9999999999.999),
        ('arid',    '%8d',    -1),
        ('state',   '%-3s',   '-'),
        ('filter',  '%-30s',  '-'),
        ('snr',     '%10.5g', -1.0),
    ],
    'netmag': [
        ('magid',       '%8d',   -1),
        ('net',         '%-8s',  '-'),
        ('orid',        '%8d',   -1),
        ('evid',        '%8d',   -1),
        ('magtype',     '%-6s',  '-'),
        ('nsta',        '%8d',   -1),
        ('magnitude',   '%7.2f', -999.0),
        ('uncertainty', '%7.2f', -1.0),
        ('auth',        '%-20s', '-'),
        ('commid',      '%8d',   -1),
    ],
    'stamag': [
        ('magid',       '%8d',   -1),
        ('ampid',       '%8d',   -1),
        ('sta',         '%-6s',  '-'),
        ('arid',        '%8d',   -1),
        ('orid',        '%8d',   -1),
        ('evid',        '%8d',   -1),
        ('phase',       '%-8s',  '-'),
        ('delta',       '%8.3f', -1.0),
        ('magtype',     '%-6s',  '-'),
        ('magnitude',   '%7.2f', -999.0),
        ('uncertainty', '%7.2f', -1.0),
        ('magres',      '%7.2f', -999.0),
        ('magdef',      '%-1s',  '-'),
        ('mmodel',      '%-15s', '-'),
        ('auth',        '%-20s', '-'),
        ('commid',      '%8d',   -1),
    ],
    'amplitude': [
        ('ampid',     '%8d',    -1),
        ('arid',      '%8d',    -1),
        ('parid',     '%8d',    -1),
        ('chan',      '%-8s',   '-'),
        ('amp',       '%10.2f', -1.0),
        ('per',       '%7.2f',  -1.0),
        ('snr',       '%10.2f', -1.0),
        ('amptime',   '%17.5f', -9999999999.999),
        ('time',      '%17.5f', -9999999999.999),
        ('duration',  '%7.2f',  -1.0),
        ('deltaf',    '%7.2f',  -1.0),
        ('amptype',   '%-8s',   '-'),
        ('units',     '%-15s',  '-'),
        ('clip',      '%-1s',   '-'),
        ('inarrival', '%-1s',   '-'),
        ('auth',      '%-20s',  '-'),
    ],
}

# Export order (metadata → waveform index → event hierarchy → magnitudes)
TABLE_ORDER = [
    'site', 'sitechan', 'sensor', 'instrument', 'wfdisc', 'wftag',
    'origin', 'origerr', 'event', 'arrival', 'assoc', 'detection',
    'netmag', 'stamag', 'amplitude',
]


def _fmt_lddate(v) -> str:
    """lddate → 'YYYY-MM-DD HH:MM:SS' (19 chars)."""
    if isinstance(v, datetime):
        return v.strftime(_LDDATE_FMT)
    if isinstance(v, str) and v.strip():
        return v.strip()[:19].ljust(19)
    return datetime.utcnow().strftime(_LDDATE_FMT)


def _str_width(fmt: str) -> int:
    """Width of a %-Ns string format (for truncation)."""
    return int(fmt.strip('%-s'))


def format_row(table: str, row: dict) -> str:
    """One fixed-width flat-file line (no newline) for *row* of *table*."""
    spec = TABLE_SPECS[table]
    parts = []
    for key, fmt, na in spec:
        v = row.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            v = na
        try:
            if fmt.endswith('s'):
                w = _str_width(fmt)
                parts.append(fmt % str(v)[:w])
            elif fmt.endswith('d'):
                parts.append(fmt % int(v))
            else:
                parts.append(fmt % float(v))
        except (TypeError, ValueError):
            # Unformattable value → NA for that column
            parts.append(fmt % (na if not fmt.endswith('s') else str(na)))
    parts.append(_fmt_lddate(row.get('lddate')))
    return " ".join(parts)


def write_table(table: str, rows: list, path: str) -> int:
    """Write *rows* of *table* to *path* (CD1.1-style fixed width).
    Returns the number of lines written."""
    lines = [format_row(table, r) for r in rows]
    with open(path, 'w') as f:
        for ln in lines:
            f.write(ln + "\n")
    print(f"  [css_export] wrote {len(lines)} row(s) → {path}")
    return len(lines)
