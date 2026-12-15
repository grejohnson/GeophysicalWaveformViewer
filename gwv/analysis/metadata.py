# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/metadata.py — Parse CSS flat files and StationXML into DB row dicts.

Supported inputs:
  • CSS 3.0 site flat file (fixed-width, 114 chars/row)
  • CSS 3.0 sitechan flat file (fixed-width, 143 chars/row)
  • CSS 3.0 sensor flat file
  • CSS 3.0 instrument flat file
  • ObsPy-readable StationXML / dataless SEED (via obspy.read_inventory)

All parsers return list[dict] ready for GWVDatabase.import_* methods.
No DB imports here — parsing is pure.
"""

import os
from datetime import datetime, timezone
from typing import Optional


# ── CSS fixed-width field helpers ─────────────────────────────────────────────

def _f(line: str, start: int, end: int, typ=str, default=None):
    """Extract a fixed-width field; return *default* on empty/error."""
    try:
        val = line[start:end].strip()
        if not val or val in ('-1', '-'):
            return default
        return typ(val)
    except Exception:
        return default


def _jdate_to_epoch(jdate: int) -> Optional[float]:
    """Convert CSS jdate (YYYYDDD) to Unix epoch, or None."""
    if jdate is None or jdate <= 0:
        return None
    try:
        dt = datetime.strptime(str(jdate), "%Y%j").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _epoch_to_jdate(epoch: float) -> int:
    """Convert Unix epoch to CSS jdate (YYYYDDD)."""
    dt = datetime.utcfromtimestamp(epoch)
    return int(dt.strftime("%Y%j"))


# ── CSS site parser ────────────────────────────────────────────────────────────
# Token-based parsing handles any column-width variant produced by different
# CSS generators.  Field order is fixed: sta ondate offdate lat lon elev
# staname[...] statype refsta dnorth deast [lddate]

def parse_site_file(filepath: str) -> list[dict]:
    """Parse a CSS 3.0 site flat file.  Returns list of site dicts."""
    import re
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            try:
                tokens = line.split()
                if len(tokens) < 7:
                    continue

                # Strip lddate from end (1 or 2 tokens)
                if re.match(r'^\d{2}:\d{2}:\d{2}', tokens[-1]):
                    tokens = tokens[:-2]   # date + time
                elif re.match(r'^\d{8}$', tokens[-1]):
                    tokens = tokens[:-1]   # date only

                # Need at least sta ondate offdate lat lon elev + statype refsta dnorth deast
                if len(tokens) < 10:
                    continue

                sta     = tokens[0]
                ondate  = int(tokens[1])
                offdate = int(tokens[2]) if tokens[2] not in ('-', '-1') else -1
                lat     = float(tokens[3])
                lon     = float(tokens[4])
                elev    = float(tokens[5]) if tokens[5] not in ('-', '-1') else 0.0

                # Last 4 tokens: statype refsta dnorth deast
                statype = tokens[-4].strip() or 'ss'
                refsta  = tokens[-3].strip() or sta
                dnorth  = float(tokens[-2]) if tokens[-2] not in ('-', '-1') else 0.0
                deast   = float(tokens[-1]) if tokens[-1] not in ('-', '-1') else 0.0

                # Everything between elev and statype is staname
                staname = ' '.join(tokens[6:-4]).strip() or '-'

                if not sta or lat is None or lon is None:
                    continue

                rows.append({
                    'sta':     sta,
                    'ondate':  ondate,
                    'offdate': offdate,
                    'lat':     lat,
                    'lon':     lon,
                    'elev':    elev,
                    'staname': staname,
                    'statype': statype,
                    'refsta':  refsta,
                    'dnorth':  dnorth,
                    'deast':   deast,
                })
            except Exception:
                continue
    return rows

# ── CSS sitechan parser ────────────────────────────────────────────────────────
# Token-based: sta chan ondate chanid offdate ctype edepth hang vang descrip[...] [lddate]

def parse_sitechan_file(filepath: str) -> list[dict]:
    """Parse a CSS 3.0 sitechan flat file.  Returns list of sitechan dicts."""
    import re
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            try:
                tokens = line.split()
                if len(tokens) < 5:
                    continue

                # Strip lddate from end
                if re.match(r'^\d{2}:\d{2}:\d{2}', tokens[-1]):
                    tokens = tokens[:-2]
                elif re.match(r'^\d{8}$', tokens[-1]):
                    tokens = tokens[:-1]

                def _tv(idx, typ=float, default=None):
                    try:
                        v = tokens[idx] if idx < len(tokens) else None
                        if v is None or v in ('-', '-1', '-12345',
                                              '-12345.0', '-12345.00',
                                              '-999', '-999.0'):
                            return default
                        return typ(v)
                    except Exception:
                        return default

                sta     = tokens[0]
                chan    = tokens[1]
                ondate  = _tv(2, int, -1)
                chanid  = _tv(3, int, -1)
                offdate = _tv(4, int, -1)
                ctype   = (tokens[5].strip() if len(tokens) > 5 else '-') or '-'
                edepth  = _tv(6, float, 0.0)
                hang    = _tv(7, float, -1.0)
                vang    = _tv(8, float, -1.0)
                descrip = ' '.join(tokens[9:]).strip() or '-'

                if not sta or not chan:
                    continue

                rows.append({
                    'sta':     sta,
                    'chan':    chan,
                    'ondate':  ondate,
                    'chanid':  chanid,
                    'offdate': offdate,
                    'ctype':   ctype,
                    'edepth':  edepth,
                    'hang':    hang,
                    'vang':    vang,
                    'descrip': descrip,
                })
            except Exception:
                continue
    return rows


# ── CSS sensor parser ──────────────────────────────────────────────────────────

def parse_sensor_file(filepath: str) -> list[dict]:
    """Parse a CSS 3.0 sensor flat file.  Best-effort column parsing."""
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 4:
                continue
            try:
                rows.append({
                    'sta':     parts[0],
                    'chan':    parts[1],
                    'time':    float(parts[2]) if parts[2] not in ('-', '-1') else -9999999999.999,
                    'endtime': float(parts[3]) if parts[3] not in ('-', '9999999999.999') else 9999999999.999,
                    'inid':    int(parts[4]) if len(parts) > 4 else -1,
                    'chanid':  int(parts[5]) if len(parts) > 5 else -1,
                    'jdate':   int(parts[6]) if len(parts) > 6 else -1,
                    'calratio': float(parts[7]) if len(parts) > 7 else 1.0,
                    'calper':  float(parts[8]) if len(parts) > 8 else -1.0,
                    'tshift':  float(parts[9]) if len(parts) > 9 else 0.0,
                    'instant': parts[10] if len(parts) > 10 else 'y',
                    'lddate':  -1.0,
                })
            except Exception:
                continue
    return rows


# ── CSS instrument parser ──────────────────────────────────────────────────────

def parse_instrument_file(filepath: str) -> list[dict]:
    """
    Parse a CSS 3.0 instrument flat file using fixed-width columns.

    insname is a 50-char field that routinely contains embedded spaces
    ("Geotech GS-13 Seismometer"), so whitespace splitting shifts every
    subsequent field — fixed-width slicing per the CSS 3.0 schema is the
    only reliable parse.  Falls back to whitespace splitting for
    non-standard (already-collapsed) files where insname has no spaces.
    """
    def _f(s, default):
        s = s.strip()
        if not s or s == '-':
            return default
        return float(s)

    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue

            # ── Fixed-width CSS 3.0 layout (0-based slices) ──
            #  inid 0:8  insname 9:59  instype 60:66  band 67  digital 69
            #  samprate 71:82  ncalib 83:99  ncalper 100:116
            #  dir 117:181  dfile 182:214  rsptype 215:221  lddate 222:239
            row = None
            if len(line) >= 82:
                try:
                    row = {
                        'inid':     int(line[0:8]),
                        'insname':  line[9:59].strip() or '-',
                        'instype':  line[60:66].strip() or '-',
                        'band':     line[67:68].strip() or '-',
                        'digital':  line[69:70].strip() or '-',
                        'samprate': _f(line[71:82], -1.0),
                        'ncalib':   _f(line[83:99], 1.0),
                        'ncalper':  _f(line[100:116], -1.0),
                        'dir':      line[117:181].strip() or '-',
                        'dfile':    line[182:214].strip() or '-',
                        'rsptype':  line[215:221].strip() or '-',
                        'lddate':   -1.0,
                    }
                except Exception:
                    row = None

            # ── Fallback: whitespace split (insname must have no spaces) ──
            if row is None:
                parts = line.split()
                if len(parts) < 3:
                    continue
                try:
                    row = {
                        'inid':    int(parts[0]) if parts[0] != '-' else -1,
                        'insname': parts[1],
                        'instype': parts[2],
                        'band':    parts[3] if len(parts) > 3 else '-',
                        'digital': parts[4] if len(parts) > 4 else '-',
                        'samprate': float(parts[5]) if len(parts) > 5 else -1.0,
                        'ncalib':  float(parts[6]) if len(parts) > 6 else 1.0,
                        'ncalper': float(parts[7]) if len(parts) > 7 else -1.0,
                        'dir':     parts[8] if len(parts) > 8 else '-',
                        'dfile':   parts[9] if len(parts) > 9 else '-',
                        'rsptype': parts[10] if len(parts) > 10 else '-',
                        'lddate':  -1.0,
                    }
                except Exception:
                    continue
            rows.append(row)

    # Resolve relative response dirs against the instrument file's location
    # so css_response can find dir/dfile later regardless of the CWD.
    base = os.path.dirname(os.path.abspath(filepath))
    for r in rows:
        d = r.get('dir') or '-'
        if d and d != '-' and not os.path.isabs(d):
            cand = os.path.normpath(os.path.join(base, d))
            if os.path.exists(os.path.join(cand, r.get('dfile') or '')):
                r['dir'] = cand
    return rows


# ── StationXML / dataless SEED parser ─────────────────────────────────────────

def parse_stationxml(filepath: str) -> dict:
    """
    Parse StationXML or dataless SEED via ObsPy.
    Returns {'site': [...], 'sitechan': [...], 'sensor': [], 'instrument': []}
    with CSS-compatible field dicts ready for GWVDatabase.import_* methods.
    """
    from obspy import read_inventory
    return inventory_to_css_rows(read_inventory(filepath))


def inventory_to_css_rows(inv) -> dict:
    """Convert an ObsPy Inventory to CSS site/sitechan row dicts — shared
    by StationXML file import and the FDSN coordinate lookup."""
    site_rows     = []
    sitechan_rows = []

    for network in inv.networks:
        for station in network.stations:
            sta     = station.code
            lat     = station.latitude
            lon     = station.longitude
            elev    = (station.elevation or 0.0) / 1000.0   # m → km
            staname = (station.site.name or '-')[:30] if station.site else '-'

            # ondate / offdate from station epoch
            ondate  = _epoch_to_jdate(station.start_date.timestamp) \
                      if station.start_date else -1
            offdate = _epoch_to_jdate(station.end_date.timestamp) \
                      if station.end_date else -1

            # Detect array vs single sensor: arrays have many channels
            # with the same refsta (we use network+station as a simple heuristic)
            statype = 'ss'
            refsta  = sta

            site_rows.append({
                'sta':     sta,
                'ondate':  ondate,
                'offdate': offdate,
                'lat':     lat,
                'lon':     lon,
                'elev':    elev,
                'staname': staname,
                'statype': statype,
                'refsta':  refsta,
                'dnorth':  0.0,
                'deast':   0.0,
            })

            # Co-located sensors (same channel code at several locations,
            # e.g. IU.COLA 00/10) each get their own sitechan row under the
            # loc-packed chan (BHZ00/BHZ10) — they can differ in hang/vang/
            # edepth.  Single-location channels stay plain.
            _locs = {}
            for channel in station.channels:
                _locs.setdefault(channel.code, set()).add(
                    (channel.location_code or '').strip())
            from ..datasources.wfdisc_source import pack_chan_loc

            for channel in station.channels:
                chan     = channel.code
                if len(_locs.get(chan, ())) > 1:
                    chan = pack_chan_loc(chan, channel.location_code)
                c_ondate = _epoch_to_jdate(channel.start_date.timestamp) \
                           if channel.start_date else ondate
                c_offdate = _epoch_to_jdate(channel.end_date.timestamp) \
                            if channel.end_date else offdate
                sitechan_rows.append({
                    'sta':     sta,
                    'chan':    chan,
                    'ondate':  c_ondate,
                    'chanid':  -1,
                    'offdate': c_offdate,
                    'ctype':   '-',
                    'edepth':  (channel.depth or 0.0) / 1000.0,
                    'hang':    channel.azimuth  if channel.azimuth  is not None else -1.0,
                    # SEED dip −90 = up; CSS vang 0 = up, 180 = down
                    'vang':    channel.dip + 90.0 if channel.dip is not None else -1.0,
                    'descrip': '-',
                    'refsta':  refsta,
                })

    return {
        'site':       site_rows,
        'sitechan':   sitechan_rows,
        'sensor':     [],
        'instrument': [],
    }


# ── NEIC / ComCat phase-export CSV ─────────────────────────────────────────────

_NEIC_PHASES_HEADER = ('channel', 'distance', 'azimuth', 'phase',
                       'arrival time', 'status', 'residual', 'weight')


def is_neic_phases_csv(filepath: str) -> bool:
    """Detect the phase CSV exported from an earthquake.usgs.gov (NEIC)
    event page: header 'Channel,Distance,Azimuth,Phase,Arrival Time,...'."""
    try:
        with open(filepath, 'r', errors='replace') as f:
            head = f.readline().strip().lstrip('\ufeff')
        cols = [c.strip().strip('"').lower() for c in head.split(',')]
        return tuple(cols[:5]) == _NEIC_PHASES_HEADER[:5]
    except Exception:
        return False


def parse_neic_phases_csv(filepath: str) -> list:
    """
    Parse a NEIC/ComCat phase-export CSV.  Columns:
        Channel (NET STA CHAN LOC), Distance (deg), Azimuth (event→station),
        Phase, Arrival Time (ISO8601), Status, Residual (s), Weight
    Returns list[dict]: sta, chan, net, loc, time, iphase, delta, esaz,
    timeres, wgt, auth ('NEIC:manual' / 'NEIC:automatic').
    """
    import csv
    from obspy import UTCDateTime
    rows = []
    with open(filepath, 'r', errors='replace', newline='') as f:
        rdr = csv.reader(f)
        header = next(rdr, None)
        if header is None:
            return rows
        for parts in rdr:
            if len(parts) < 5 or not parts[0].strip():
                continue
            try:
                ch_toks = parts[0].split()
                net  = ch_toks[0] if len(ch_toks) > 0 else '-'
                sta  = ch_toks[1] if len(ch_toks) > 1 else '-'
                chan = ch_toks[2] if len(ch_toks) > 2 else '-'
                loc  = ch_toks[3] if len(ch_toks) > 3 else ''
                if loc in ('--', '-'):
                    loc = ''
                status = (parts[5].strip().lower()
                          if len(parts) > 5 and parts[5].strip() else '?')

                def _num(idx, default):
                    try:
                        return float(parts[idx])
                    except (IndexError, ValueError):
                        return default

                rows.append({
                    'net':     net,
                    'sta':     sta,
                    'chan':    chan,
                    'loc':     loc,
                    'delta':   _num(1, -1.0),
                    'esaz':    _num(2, -1.0),
                    'iphase':  parts[3].strip() or '?',
                    'time':    float(UTCDateTime(parts[4].strip())),
                    'auth':    f'NEIC:{status}'[:15],
                    'timeres': _num(6, -999.0),
                    'wgt':     _num(7, -1.0),
                })
            except Exception as e:
                print(f"  NEIC phases: bad row {parts[:2]}: {e}")
    return rows


def fetch_missing_sites(db, net_stas, epoch=None) -> int:
    """
    Fetch station coordinates from the IRIS FDSN station service for any
    stations that lack a site row valid at *epoch*, and upsert them into
    the site table so bulletin arrivals are usable in the locator even
    without waveform access.

    net_stas : iterable of (net, sta) tuples; net may be '' (unknown).
    epoch    : event epoch time (restricts station-epoch query window).
    Returns the number of site rows imported.
    """
    import re
    from obspy import UTCDateTime

    missing = {}   # sta -> set of known nets ('' excluded)
    for net, sta in set(net_stas):
        sta = (sta or '').strip()
        if not sta:
            continue
        try:
            if db.get_site(sta, epoch) is not None:
                continue
        except Exception:
            continue
        # FDSN/SEED station codes: 1-5 alphanumeric.  Invalid codes make
        # the server 400 the entire batch, so screen them out up front.
        if not re.fullmatch(r'[A-Za-z0-9]{1,5}', sta):
            print(f"  [sites] skipping non-FDSN station code: {sta!r}")
            continue
        missing.setdefault(sta, set())
        net = (net or '').strip()
        if net and net != '--':
            missing[sta].add(net)
    if not missing:
        return 0

    from ..datasources.fdsn_client import make_fdsn_client
    try:
        cli = make_fdsn_client("EARTHSCOPE", timeout=60)
    except Exception as e:
        print(f"  [sites] FDSN client init failed: {e}")
        return 0

    t = UTCDateTime(epoch) if epoch else None
    rows = []
    stas = sorted(missing)
    for i in range(0, len(stas), 40):
        chunk = stas[i:i + 40]
        kw = {'station': ','.join(chunk), 'level': 'station'}
        if t is not None:
            kw['starttime'] = t - 86400.0
            kw['endtime'] = t + 86400.0
        try:
            inv = cli.get_stations(**kw)
        except Exception as e:
            if 'No data available' in str(e):
                continue
            # A single bad code 400s the whole batch — fall back to
            # per-station queries so one oddball doesn't sink the rest.
            print(f"  [sites] FDSN batch query failed "
                  f"({chunk[0]}…, n={len(chunk)}): {e}")
            inv = None
            for _one in chunk:
                kw1 = dict(kw); kw1['station'] = _one
                try:
                    _iv = cli.get_stations(**kw1)
                    inv = (inv + _iv) if inv is not None else _iv
                except Exception:
                    pass
            if inv is None:
                continue
        for net_obj in inv:
            for st_obj in net_obj:
                sta = st_obj.code
                nets = missing.get(sta)
                if nets is None:
                    continue          # already resolved or not requested
                if nets and net_obj.code not in nets:
                    continue          # known net disagrees — skip imposter
                ondate = (int(st_obj.start_date.strftime('%Y%j'))
                          if st_obj.start_date else -1)
                offdate = (int(st_obj.end_date.strftime('%Y%j'))
                           if st_obj.end_date else -1)
                staname = '-'
                try:
                    if st_obj.site and st_obj.site.name:
                        staname = str(st_obj.site.name)[:50]
                except Exception:
                    pass
                rows.append({
                    'sta':     sta,
                    'ondate':  ondate,
                    'offdate': offdate,
                    'lat':     float(st_obj.latitude),
                    'lon':     float(st_obj.longitude),
                    'elev':    float(st_obj.elevation or 0.0) / 1000.0,
                    'staname': staname,
                    'statype': 'ss',
                    'refsta':  sta,
                    'dnorth':  0.0,
                    'deast':   0.0,
                })
                missing.pop(sta, None)   # first (net-consistent) match wins

    if rows:
        db.import_site(rows)
        print(f"  [sites] fetched {len(rows)} station coordinate(s) "
              f"from IRIS for bulletin arrivals")
    if missing:
        print(f"  [sites] no FDSN coordinates found for: "
              f"{', '.join(sorted(missing))}")
    return len(rows)


def import_neic_phases(filepath: str, db, orid=None) -> dict:
    """
    Import a NEIC phase CSV into the arrival table; when *orid* is given,
    also write assoc rows (delta / esaz / timeres / wgt) so the arrivals
    are immediately usable in the locator.  Arrivals whose sta+time already
    exist (±0.5 s) are skipped, so re-import is safe.
    Lane placement / waveform matching is deferred to picks.load_db_picks(),
    which re-resolves channel-aware on every trace load.
    """
    rows = parse_neic_phases_csv(filepath)
    n_arr = n_assoc = n_dup = 0
    for r in rows:
        try:
            # Duplicate = a pick at this station and time on the SAME sensor
            # (or one with no location, as before) — NEIC's 00 and 10 picks
            # of one event are two picks, not a duplicate
            from ..datasources.wfdisc_source import split_chan_loc
            _new_loc = (r.get('loc') or '').strip()
            _exist = db.get_picks(sta=r['sta'], t0=r['time'] - 0.5,
                                  t1=r['time'] + 0.5)
            if any(split_chan_loc(str(e.get('chan') or ''))[1] in ('', _new_loc)
                   for e in _exist):
                n_dup += 1
                continue
            # Keep the location: NEIC picks on IU.COLA.10.BHZ store 'BHZ10'
            # (same packing rule as GWV's own CSS rows) so they land on the
            # loc-10 lane; blank-location picks are stored as before
            from ..datasources.wfdisc_source import pack_chan_loc
            _chan = (pack_chan_loc(r['chan'], r.get('loc') or '')
                     if (r.get('loc') or '').strip() not in ('', '--')
                     else r['chan'])
            arid = db.add_pick(
                sta=r['sta'], chan=_chan, time_epoch=r['time'],
                phase=r['iphase'], auth=r['auth'])
            n_arr += 1
            if orid is not None:
                db.associate(arid=arid, orid=orid, phase=r['iphase'],
                             sta=r['sta'], delta=r['delta'],
                             esaz=r['esaz'], timeres=r['timeres'],
                             wgt=r['wgt'])
                n_assoc += 1
        except Exception as e:
            print(f"  NEIC phases: import failed {r['sta']} "
                  f"{r['iphase']}: {e}")
    if n_dup:
        print(f"  NEIC phases: {n_dup} duplicate arrival(s) skipped")
    # Fetch coordinates for arrival stations with no site metadata so
    # these picks are usable in the locator without waveform access.
    try:
        _epoch = min((r['time'] for r in rows), default=None)
        n_sites = fetch_missing_sites(
            db, [(r.get('net', ''), r['sta']) for r in rows], epoch=_epoch)
    except Exception as e:
        print(f"  NEIC phases: site fetch failed: {e}")
        n_sites = 0
    counts = {'arrival': n_arr}
    if n_sites:
        counts['site'] = n_sites
    if orid is not None:
        counts['assoc'] = n_assoc
    return counts


# ── Auto-detect and import ─────────────────────────────────────────────────────

def parse_arrival_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 arrival flat file.
    Uses whitespace splitting (no spaces inside individual CSS arrival fields).
    Returns list[dict] with keys: sta, time, arid, chan, iphase, deltim,
    azimuth, delaz, slow, delslo, amp, snr, auth.
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 8:
                continue
            try:
                def _fv(idx, typ=float, default=None):
                    try:
                        v = parts[idx]
                        if v in ('-', '-1', '-999', '-999.0', '-999.00',
                                 '-1.00', '-1.0', '-1.000'):
                            return default
                        return typ(v)
                    except Exception:
                        return default

                row = {
                    'sta':     parts[0],
                    'time':    float(parts[1]),
                    'arid':    int(parts[2]),
                    'jdate':   _fv(3, int),
                    'stassid': _fv(4, int, -1),
                    'chanid':  _fv(5, int, -1),
                    'chan':    parts[6] if len(parts) > 6 else '-',
                    'iphase':  parts[7] if len(parts) > 7 else '?',
                    'deltim':  _fv(9),
                    'azimuth': _fv(10),
                    'delaz':   _fv(11),
                    'slow':    _fv(12),
                    'delslo':  _fv(13),
                    'amp':     _fv(16),
                    'snr':     _fv(21),
                    'auth':    parts[23] if len(parts) > 23 else 'imported',
                }
                rows.append(row)
            except Exception:
                continue
    return rows


def parse_origin_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 origin flat file.
    Returns list[dict] with keys: lat, lon, depth, time, orid, evid,
    mb, ms, ml, etype, auth.
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 6:
                continue
            try:
                def _fv(idx, typ=float, default=None):
                    try:
                        v = parts[idx]
                        if v in ('-', '-1', '-999', '-999.0', '-999.00',
                                 '-1.00', '-1.0', '-999.0000'):
                            return default
                        return typ(v)
                    except Exception:
                        return default

                row = {
                    'lat':   float(parts[0]),
                    'lon':   float(parts[1]),
                    'depth': float(parts[2]),
                    'time':  float(parts[3]),
                    'orid':  int(parts[4]),
                    'evid':  _fv(5, int),
                    'nass':  _fv(7, int, -1),
                    'ndef':  _fv(8, int, -1),
                    'mb':    _fv(15),
                    'mbid':  _fv(16, int, -1),     # → netmag.magid (remapped
                    'ms':    _fv(17),
                    'msid':  _fv(18, int, -1),     #   on import with the
                    'ml':    _fv(19),
                    'mlid':  _fv(20, int, -1),     #   dataset's netmags)
                    'algorithm': (parts[21] if len(parts) > 21
                                  and parts[21] != '-' else '-'),
                    'etype': parts[12] if len(parts) > 12 and parts[12] != '-1' else '-',
                    'auth':  parts[22] if len(parts) > 22 else 'imported',
                }
                rows.append(row)
            except Exception:
                continue
    return rows


def _tok_fv(parts, idx, typ=float, default=None):
    """Token field: return *default* on missing/null-sentinel/parse error."""
    try:
        v = parts[idx]
        if v in ('-', '-1', '-999', '-999.0', '-999.00', '-999.0000',
                 '-1.0', '-1.00', '-1.000'):
            return default
        return typ(v)
    except Exception:
        return default


def _strip_lddate(tokens: list) -> list:
    """Drop a trailing CSS lddate: 'YYYYMMDD HH:MM:SS', 'YYYYMMDD',
    'YYYY-MM-DD [HH:MM:SS]', or Oracle-style 'DD-MON-YY[YY]'."""
    import re
    if not tokens:
        return tokens
    if re.match(r'^\d{2}:\d{2}:\d{2}', tokens[-1]) and len(tokens) > 1:
        return tokens[:-2]      # date + time as two tokens
    if re.match(r'^\d{8}$', tokens[-1]) \
            or re.match(r'^\d{4}-\d{2}-\d{2}$', tokens[-1]) \
            or re.match(r'^\d{1,2}-[A-Za-z]{3}-\d{2,4}$', tokens[-1]):
        return tokens[:-1]
    return tokens


def parse_assoc_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 assoc flat file (token order: arid orid sta phase
    belief delta seaz esaz timeres timedef azres azdef slores slodef
    emares wgt vmodel commid lddate).
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 4:
                continue
            try:
                rows.append({
                    'arid':    int(parts[0]),
                    'orid':    int(parts[1]),
                    'sta':     parts[2],
                    'phase':   parts[3],
                    'belief':  _tok_fv(parts, 4),
                    'delta':   _tok_fv(parts, 5),
                    'seaz':    _tok_fv(parts, 6),
                    'esaz':    _tok_fv(parts, 7),
                    'timeres': _tok_fv(parts, 8),
                    'timedef': _tok_fv(parts, 9, str, '-'),
                    'azres':   _tok_fv(parts, 10),
                    'azdef':   _tok_fv(parts, 11, str, '-'),
                    'slores':  _tok_fv(parts, 12),
                    'slodef':  _tok_fv(parts, 13, str, '-'),
                    'emares':  _tok_fv(parts, 14),
                    'wgt':     _tok_fv(parts, 15),
                    'vmodel':  _tok_fv(parts, 16, str, '-'),
                })
            except Exception:
                continue
    return rows


def parse_origerr_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 origerr flat file (token order: orid sxx syy szz stt
    sxy sxz syz stx sty stz sdobs smajax sminax strike sdepth stime conf
    commid lddate).
    """
    keys = ('sxx', 'syy', 'szz', 'stt', 'sxy', 'sxz', 'syz',
            'stx', 'sty', 'stz', 'sdobs', 'smajax', 'sminax',
            'strike', 'sdepth', 'stime', 'conf')
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                row = {'orid': int(parts[0])}
                for i, k in enumerate(keys):
                    row[k] = _tok_fv(parts, i + 1)
                rows.append(row)
            except Exception:
                continue
    return rows


def parse_event_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 event flat file (token order: evid evname prefor auth
    commid lddate).  evname may contain spaces, so the row is parsed from
    both ends.
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            tokens = _strip_lddate(line.split())
            if len(tokens) < 5:
                continue
            try:
                rows.append({
                    'evid':   int(tokens[0]),
                    'evname': ' '.join(tokens[1:-3]) or '-',
                    'prefor': _tok_fv(tokens, len(tokens) - 3, int, -1),
                    'auth':   tokens[-2],
                })
            except Exception:
                continue
    return rows


def parse_netmag_file(filepath: str) -> list:
    """
    Parse a CSS 3.0 netmag flat file (token order: magid net orid evid
    magtype nsta magnitude uncertainty auth commid lddate).
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 7:
                continue
            try:
                rows.append({
                    'magid':       int(parts[0]),
                    'net':         parts[1],
                    'orid':        _tok_fv(parts, 2, int, -1),
                    'evid':        _tok_fv(parts, 3, int, -1),
                    'magtype':     parts[4],
                    'nsta':        _tok_fv(parts, 5, int, -1),
                    'magnitude':   float(parts[6]),
                    'uncertainty': _tok_fv(parts, 7, float, -999.0),
                    'auth':        _tok_fv(parts, 8, str, 'imported'),
                })
            except Exception:
                continue
    return rows


def parse_stamag_file(filepath: str) -> list:
    """
    Parse a stamag flat file.  Handles both layouts:
      KB Core:  magid ampid sta arid orid evid phase delta magtype
                magnitude uncertainty magres magdef mmodel auth commid lddate
      CSS 3.0:  magid sta arid orid evid phase delta magtype
                magnitude uncertainty auth commid lddate       (no ampid,
                no magres/magdef/mmodel)
    Layout is detected per line: KB Core has an integer ampid at token 1,
    CSS 3.0 has the (alphanumeric) station there.
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 9:
                continue
            try:
                # KB Core layout: token 1 is the integer ampid.
                kb_layout = parts[1].lstrip('-').isdigit()
                o = 1 if kb_layout else 0   # index offset after magid
                rows.append({
                    'magid':       int(parts[0]),
                    'ampid':       int(parts[1]) if kb_layout else -1,
                    'sta':         parts[1 + o],
                    'arid':        _tok_fv(parts, 2 + o, int, -1),
                    'orid':        _tok_fv(parts, 3 + o, int, -1),
                    'evid':        _tok_fv(parts, 4 + o, int, -1),
                    'phase':       _tok_fv(parts, 5 + o, str, '-'),
                    'delta':       _tok_fv(parts, 6 + o),
                    'magtype':     _tok_fv(parts, 7 + o, str, '-'),
                    'magnitude':   float(parts[8 + o]),
                    'uncertainty': _tok_fv(parts, 9 + o, float, -999.0),
                    'magres':      _tok_fv(parts, 10 + o) if kb_layout else None,
                    'magdef':      (_tok_fv(parts, 11 + o, str, '-')
                                    if kb_layout else '-'),
                    'mmodel':      (_tok_fv(parts, 12 + o, str, '-')
                                    if kb_layout else '-'),
                    'auth':        _tok_fv(parts, (13 + o) if kb_layout
                                           else 10, str, 'imported'),
                })
            except Exception:
                continue
    return rows


def parse_amplitude_file(filepath: str) -> list:
    """
    Parse a KB Core amplitude flat file (token order: ampid arid parid
    chan amp per snr amptime time duration deltaf amptype units clip
    inarrival auth lddate).
    """
    rows = []
    with open(filepath, 'r', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) < 5:
                continue
            try:
                rows.append({
                    'ampid':     int(parts[0]),
                    'arid':      _tok_fv(parts, 1, int, -1),
                    'parid':     _tok_fv(parts, 2, int, -1),
                    'chan':      _tok_fv(parts, 3, str, '-'),
                    'amp':       float(parts[4]),
                    'per':       _tok_fv(parts, 5),
                    'snr':       _tok_fv(parts, 6),
                    'amptime':   _tok_fv(parts, 7),
                    'time':      _tok_fv(parts, 8),
                    'duration':  _tok_fv(parts, 9),
                    'deltaf':    _tok_fv(parts, 10),
                    'amptype':   _tok_fv(parts, 11, str, '-'),
                    'units':     _tok_fv(parts, 12, str, '-'),
                    'clip':      _tok_fv(parts, 13, str, '-'),
                    'inarrival': _tok_fv(parts, 14, str, '-'),
                    'auth':      _tok_fv(parts, 15, str, 'imported'),
                })
            except Exception:
                continue
    return rows


# CSS tables imported through GWVDatabase.import_css_tables — ids are
# remapped old → new across all tables of ONE import, so a dataset's files
# must be imported together (import_css_station_files)
_CSS_STATION_PARSERS = {
    'sitechan':   parse_sitechan_file,
    'site':       parse_site_file,
    'sensor':     parse_sensor_file,
    'instrument': parse_instrument_file,
    'arrival':    parse_arrival_file,
    'origerr':    parse_origerr_file,
    'assoc':      parse_assoc_file,
    'event':      parse_event_file,
    'netmag':     parse_netmag_file,
    'stamag':     parse_stamag_file,
    'amplitude':  parse_amplitude_file,
    'origin':     parse_origin_file,
}


def _css_station_table(filepath: str):
    """CSS table name for a flat file, or None — same name/extension
    routing (and order) as import_metadata_file always used."""
    ext  = os.path.splitext(filepath)[1].lower()
    name = os.path.basename(filepath).lower()
    if ext in ('.xml', '.stationxml', '.csv', '.txt'):
        return None
    if 'sitechan' in name or ext == '.sitechan':
        return 'sitechan'
    if 'site' in name or ext == '.site':
        return 'site'
    if 'sensor' in name or ext == '.sensor':
        return 'sensor'
    if 'instrument' in name or ext == '.instrument':
        return 'instrument'
    for t in ('arrival', 'origerr', 'assoc', 'event', 'netmag', 'stamag',
              'amplitude', 'origin'):
        if ext == '.' + t or t in name:
            return t
    return None


def _note_links(counts: dict, rep: dict):
    """Fold import_css_tables link problems into the per-table counts."""
    for k in ('unlinked', 'ambiguous', 'skipped'):
        if rep.get(k):
            counts[k] = counts.get(k, 0) + len(rep[k])
    if rep.get('no_instrument'):
        counts['no_instrument'] = (counts.get('no_instrument', 0)
                                   + rep['no_instrument'])


def css_dataset_key(path: str) -> tuple:
    """Which dataset a CSS flat file belongs to: (folder, filename prefix)
    — A.origin, A.assoc, A.wfdisc … are one dataset, B.* another.  The ids
    inside a CSS dataset only mean something together, so each dataset is
    imported on its own (import_css_datasets).  A file without a CSS table
    extension is a dataset of its own."""
    d = os.path.dirname(os.path.abspath(path))
    base = os.path.basename(path)
    stem, ext = os.path.splitext(base)
    e = ext.lower().lstrip('.')
    if e in _CSS_STATION_PARSERS or e == 'wfdisc':
        return (d, stem)
    return (d, base)


def css_table_for_ext(path: str):
    """CSS table for a file by its EXTENSION only (companion-file scan)."""
    e = os.path.splitext(path)[1].lower().lstrip('.')
    return e if e in _CSS_STATION_PARSERS else None


def import_css_datasets(groups: dict, db, fill: bool = True) -> dict:
    """THE entry point for CSS flat-file data: *groups* maps a dataset key
    (css_dataset_key) → {table: rows}.  Each dataset is ONE
    import_css_tables call — one transaction, one set of id maps — so two
    datasets that both number their ids from 1 can never be cross-linked.
    A failed dataset is rolled back on its own and reported under
    'import_error'; the others still import.  Returns per-table counts
    plus 'unlinked' / 'ambiguous' / 'skipped' / 'no_instrument' /
    'import_error' and 'wfids' {key: [wfid, ...]}."""
    counts, errors, wfids = {}, [], {}
    for key, tables in groups.items():
        tables = {t: rows for t, rows in tables.items() if rows}
        if not tables:
            continue
        try:
            rep = db.import_css_tables(tables, fill=False)
        except Exception as exc:
            errors.append(f"{os.path.join(*key)}: {exc}")
            print(f"  CSS import of dataset {os.path.join(*key)} FAILED, "
                  f"rolled back: {exc}")
            continue
        for t, rows in tables.items():
            counts[t] = counts.get(t, 0) + len(rows)
        _note_links(counts, rep)
        wfids[key] = rep.get('wfids', [])
    if fill:
        try:
            db.fill_chanids()
        except Exception as exc:
            print(f"  chanid fill-in after import failed: {exc}")
    if errors:
        counts['import_error'] = "\n".join(errors)
    counts['wfids'] = wfids
    return counts


def import_css_station_files(paths: list, db) -> tuple:
    """Import CSS flat files (station tables, arrival, origin, event,
    assoc, origerr, netmag, amplitude, stamag), grouped by dataset
    (css_dataset_key) — one shared import per dataset, never one import
    across datasets.  Returns (counts, remaining_paths) — the paths this
    did not handle."""
    groups, rest = {}, []
    for p in paths:
        t = _css_station_table(p)
        if t is None:
            rest.append(p)
            continue
        rows = _CSS_STATION_PARSERS[t](p)
        groups.setdefault(css_dataset_key(p), {}).setdefault(t, []).extend(rows)
    counts = import_css_datasets(groups, db) if groups else {}
    counts.pop('wfids', None)
    return counts, rest


def import_metadata_file(filepath: str, db, orid=None) -> dict:
    """
    Auto-detect file type and import into *db* (a GWVDatabase instance).
    Returns a dict with counts of rows imported per table.
    Handles: site, sitechan, sensor, instrument, StationXML,
             arrival, origin, origerr, assoc, event, netmag,
             stamag, amplitude, NEIC phase-export CSV.
    *orid*: active origin — NEIC phase arrivals get assoc rows to it.
    """
    ext  = os.path.splitext(filepath)[1].lower()
    counts: dict = {}

    # NEIC/ComCat phase CSV — header-detected, before name-based routing
    if ext in ('.csv', '.txt') and is_neic_phases_csv(filepath):
        return import_neic_phases(filepath, db, orid=orid)

    # StationXML / dataless SEED
    if ext in ('.xml', '.stationxml') or _is_stationxml(filepath):
        data = parse_stationxml(filepath)
        db.import_site(data['site']);          counts['site']     = len(data['site'])
        db.import_sitechan(data['sitechan']);  counts['sitechan'] = len(data['sitechan'])
        return counts

    # CSS flat files identified by extension / name: the shared import
    # (ids remapped, references to ids outside this import skipped).  A
    # single file can only reference itself — import a dataset's files
    # together (import_css_station_files) to keep their links.
    _tbl = _css_station_table(filepath)
    if _tbl is not None:
        counts, _rest = import_css_station_files([filepath], db)
    else:
        # Try StationXML as a last resort
        try:
            data = parse_stationxml(filepath)
            db.import_site(data['site']);         counts['site']     = len(data['site'])
            db.import_sitechan(data['sitechan']); counts['sitechan'] = len(data['sitechan'])
        except Exception:
            raise ValueError(
                f"Cannot determine metadata type for: {os.path.basename(filepath)}\n"
                "Expected: .site, .sitechan, .sensor, .instrument, "
                ".arrival, .origin, or StationXML (.xml)"
            )
    return counts


def _is_stationxml(filepath: str) -> bool:
    """Peek at first bytes to detect XML."""
    try:
        with open(filepath, 'rb') as f:
            head = f.read(64)
        return head.lstrip().startswith(b'<?xml') or b'FDSNStationXML' in head
    except Exception:
        return False
