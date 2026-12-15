# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/db.py — GWVDatabase: the sole database interface for GWV.

ALL database operations go through this class.  No other module imports
Pisces or SQLAlchemy directly.  Switching backends (SQLite → PostgreSQL →
Oracle) requires only changing the connection string passed to __init__.

CSS 3.0 tables managed here:
  site, sitechan, sensor, instrument,
  wfdisc, arrival, origin, event, assoc, lastid
"""

from gwv.constants import dbg as _dbg
import os
import time
from datetime import datetime

from ..constants import DEBUG as _DEBUG

import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

# CSS 3.0 ORM table definitions (standalone, no Pisces dependency)
from . import kbcore as kb
_VALID_SITECHAN_KEYS = frozenset(c.key for c in kb.Sitechan.__table__.columns)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _now_epoch() -> float:
    return time.time()


def _now_lddate() -> datetime:
    """Return current UTC time as a datetime for Pisces lddate (DateTime) columns."""
    return datetime.utcnow()


def _coerce_lddate(r: dict) -> dict:
    """
    Return a copy of *r* with lddate set to datetime.utcnow().

    Pisces declares lddate as a DateTime column; SQLAlchemy rejects float/int
    epoch values.  All bulk-import callers (SAC extractor, CSS parsers) supply
    floats, so we always overwrite with the current UTC time.
    """
    out = dict(r)
    out['lddate'] = datetime.utcnow()
    return out


def _jdate(epoch: float) -> int:
    """Convert epoch seconds to CSS jdate (YYYYDDD)."""
    dt = datetime.utcfromtimestamp(epoch)
    return int(dt.strftime("%Y%j"))


def _jdate_to_epoch(jd: int) -> float:
    """Convert CSS jdate (YYYYDDD) to epoch seconds at 00:00 UTC of that day."""
    import calendar
    return float(calendar.timegm(
        datetime.strptime(str(int(jd)), "%Y%j").utctimetuple()))


_CSS_T_NULL_LO = -9999999999.999
_CSS_T_NULL_HI = 9999999999.999


# ── chanid resolution — ONE rule for import, add_pick and fill_chanids ──────
# A wfdisc / arrival / sensor row belongs to the sitechan row with the same
# sta, the same CSS chan (loc-packed for co-located sensors, BHZ00) and an
# ondate/offdate epoch covering the row's time.  More than one candidate →
# ambiguous → -1 (a wrong link is worse than no link).

def _sitechan_index(session: Session, stas=None) -> dict:
    """{sta: [(chan, ondate, offdate, chanid), ...]} for the resolver."""
    q = session.query(kb.Sitechan.sta, kb.Sitechan.chan, kb.Sitechan.ondate,
                      kb.Sitechan.offdate, kb.Sitechan.chanid)
    if stas is not None:
        q = q.filter(kb.Sitechan.sta.in_(list(stas)))
    idx = {}
    for sta, chan, on, off, cid in q.all():
        idx.setdefault(sta, []).append((chan or '', on, off, cid))
    return idx


def _sc_covers(on, off, epoch) -> bool:
    """Does the sitechan epoch [ondate, offdate] cover *epoch*?  *epoch* is
    a time (wfdisc / arrival) or a (t0, t1) range (a sensor epoch) — a
    range matches when the two epochs overlap."""
    if isinstance(epoch, (tuple, list)):
        t0, t1 = epoch
    else:
        t0 = t1 = epoch
    lo_open = t0 is None or t0 <= -9999999999
    hi_open = t1 is None or t1 >= 9999999999
    if not hi_open and on is not None and on > 0 and on > _jdate(t1):
        return False                      # sitechan starts after the row
    if (not lo_open and off is not None and off != -1
            and off < _jdate(t0)):
        return False                      # sitechan ended before the row
    return True


def _loc_variants(session: Session, stas=None, extra=()) -> dict:
    """{(sta, base chan): {location, ...}} — the non-blank locations seen
    in the wfdisc and arrival chans (BHZ00 → '00') of *stas*, plus
    *extra* (sta, chan[, loc]) tuples not yet in the database."""
    from ..datasources.wfdisc_source import split_chan_loc
    out = {}

    def _add(sta, chan, loc=None):
        b, l = split_chan_loc(str(chan or '').strip())
        l = l or (loc or '').strip()
        if l:
            out.setdefault((sta, b), set()).add(l)
    for model in (kb.Wfdisc, kb.Arrival):
        q = session.query(model.sta, model.chan).distinct()
        if stas is not None:
            q = q.filter(model.sta.in_(list(stas)))
        for sta, chan in q.all():
            _add(sta, chan)
    for e in extra:
        _add(*e)
    return out


def _resolve_chanid(index: dict, sta: str, chan: str, epoch,
                    loc: str = None, variants: dict = None) -> tuple:
    """(chanid, status) — status 'ok' | 'none' | 'ambiguous'.

    Tiers, first that has candidates wins: the loc-packed chan when a
    location hint is known (loaded traces), then the exact chan.  A packed
    chan (BHZ10) falls back to a plain BHZ sitechan row ONLY when *variants*
    shows this station has that channel at no other location — otherwise
    the plain row may describe 00, and a wrong link is worse than none."""
    from ..datasources.wfdisc_source import split_chan_loc, pack_chan_loc
    chan = (chan or '').strip()
    rows = index.get(sta) or ()
    base, ploc = split_chan_loc(chan)
    tiers = []
    if loc and not ploc:
        tiers.append(pack_chan_loc(base, loc))
    tiers.append(chan)
    if ploc and variants is not None \
            and variants.get((sta, base), {ploc}) <= {ploc}:
        tiers.append(base)
    for c in dict.fromkeys(tiers):
        cands = [cid for (sc, on, off, cid) in rows
                 if sc == c and _sc_covers(on, off, epoch)]
        if len(cands) == 1:
            return int(cands[0]), 'ok'
        if len(cands) > 1:
            return -1, 'ambiguous'
    return -1, 'none'


def _chanid_still_valid(index: dict, chanid, sta, chan, epoch,
                        variants: dict = None) -> bool:
    """An existing link is kept if its sitechan row still exists, is the
    same channel and its epoch covers *epoch*.  Same channel: identical
    chan, a plain row chan linked to a packed sitechan (location known at
    load), or a packed row chan linked to a plain sitechan only when the
    station has that channel at no other location (_resolve_chanid)."""
    from ..datasources.wfdisc_source import split_chan_loc
    if chanid is None or chanid <= 0:
        return False
    chan = (chan or '').strip()
    rb, rl = split_chan_loc(chan)
    for (sc, on, off, cid) in index.get(sta) or ():
        if cid != chanid:
            continue
        sb, sl = split_chan_loc(sc)
        if sb != rb or not _sc_covers(on, off, epoch):
            return False
        if rl and not sl:                 # packed row → plain sitechan
            return (variants is not None
                    and variants.get((sta, rb), {rl}) <= {rl})
        return not (rl and sl and rl != sl)
    return False


def _resp_path(r) -> str | None:
    """Absolute path of an instrument's response file, or None when dir
    is not absolute or the file does not exist (never merge on that)."""
    d = str(r.get('dir') or '').strip()
    f = str(r.get('dfile') or '').strip()
    if not d or d == '-' or not f or f == '-' or not os.path.isabs(d):
        return None
    p = os.path.normpath(os.path.join(d, f))
    return os.path.realpath(p) if os.path.exists(p) else None


def _same_val(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)))
        except (TypeError, ValueError):
            return False
    # CSS string nulls: None, '' and '-' are the same "no value"
    _n = lambda v: '' if v is None or str(v).strip() in ('', '-') else str(v).strip()
    return _n(a) == _n(b)


def _find_instrument(session: Session, r: dict):
    """Existing instrument row that IS this instrument: same name, type,
    response file (resolved absolute path) and calibration.  A row whose
    response file can't be resolved (relative dir, missing file) matches
    NOTHING — a duplicate row costs nothing, a wrong merge points a station
    at another station's response.  The name alone (e.g. 'Streckeisen
    STS-2') never merges two stations."""
    path = _resp_path(r)
    if path is None:
        return None
    cands = session.query(kb.Instrument).filter_by(
        insname=r.get('insname'), instype=r.get('instype')).all()
    for ex in cands:
        exd = _row_to_dict(ex)
        if _resp_path(exd) != path:
            continue
        if all(_same_val(exd.get(k), r.get(k))
               for k in ('samprate', 'ncalib', 'ncalper', 'rsptype')):
            return ex
    return None


def _map_put(rep: dict, mp: dict, kind: str, old: int, new: int):
    """Record file id *old* → project id *new*.  The same file id used by
    two DIFFERENT rows of one dataset is a conflict: the id is dropped from
    the map by _map_finish, so nothing is attached to the wrong row."""
    if old in mp and mp[old] != new:
        rep.setdefault('_conflicts', {}).setdefault(kind, set()).add(old)
    else:
        mp[old] = new


def _map_finish(rep: dict, mp: dict, kind: str):
    for old in rep.get('_conflicts', {}).pop(kind, ()):
        mp.pop(old, None)
        rep['ambiguous'].append(
            f"{kind} {old} is used by more than one row in this dataset — "
            f"references to it are not attached")


def _bump_lastid(session: Session, keyname: str, value: int):
    """Raise the lastid counter *keyname* to at least *value*, creating the
    row (with lddate) if absent.  Never lowers a counter."""
    lid = session.get(kb.Lastid, keyname)
    if lid is None:
        session.add(kb.Lastid(keyname=keyname, keyvalue=int(value),
                              lddate=_now_lddate()))
    elif (lid.keyvalue or 0) < value:
        lid.keyvalue = int(value)
        lid.lddate = _now_lddate()
    session.flush()


def _next_id(session: Session, table_name: str, id_col: str) -> int:
    """
    Next unique integer ID for *table_name*.*id_col*.

    max(lastid counter, MAX(id) in the table) + 1, and the counter is
    advanced to it — so an ID is never reused, even after the newest row
    is deleted, and a stale/missing counter can never collide with rows
    already in the table.
    """
    keyname = f"{table_name}.{id_col}"
    try:
        mx = session.execute(
            sa.text(f"SELECT MAX({id_col}) FROM {table_name}")
        ).scalar() or 0
    except Exception as e:
        _dbg(1, f"analysis.db._next_id MAX swallowed: {e}")
        mx = 0
    try:
        lid = session.get(kb.Lastid, keyname)
        cnt = (lid.keyvalue or 0) if lid is not None else 0
        nxt = max(cnt, mx) + 1
        _bump_lastid(session, keyname, nxt)
        return nxt
    except Exception as e:
        _dbg(1, f"analysis.db._next_id lastid swallowed: {e}")
        return mx + 1


def create_temp_db() -> 'GWVDatabase':
    """Create a fresh in-memory SQLite database for sessionless operation."""
    return GWVDatabase("sqlite://")


# ── Main class ─────────────────────────────────────────────────────────────────

class GWVDatabase:
    """
    Single interface for all GWV database operations.
    Wraps Pisces ORM tables via SQLAlchemy.
    """

    def __init__(self, connection_string: str, init: bool = True):
        """
        Open (or create) the database at *connection_string*.
        For SQLite: 'sqlite:///path/to/project.db'
        For PostgreSQL: 'postgresql://user:pass@host:5432/dbname'
        """
        self._conn_str = connection_string
        # In-memory SQLite requires StaticPool so all sessions share the
        # same connection — without it each new session gets a fresh empty
        # database and tables created in _init_schema() are invisible.
        if connection_string in ("sqlite://", "sqlite:///:memory:"):
            from sqlalchemy.pool import StaticPool
            self._engine = sa.create_engine(
                connection_string,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                future=True,
            )
        else:
            self._engine = sa.create_engine(connection_string, future=True)
        # init=False: read-only use (e.g. the save summary reading the SAVED
        # project.db) — no schema creation, no purge, nothing written
        if init:
            self._init_schema()
            self.purge_orphan_detections()
            self.purge_orphan_remarks()

    def _init_schema(self):
        """Create all CSS 3.0 tables if they don't exist."""
        # Pisces table classes carry their own metadata
        tables = [
            kb.Site, kb.Sitechan, kb.Sensor, kb.Instrument,
            kb.Wfdisc, kb.Wftag, kb.Arrival, kb.Detection, kb.Origin,
            kb.Event, kb.Assoc, kb.Origerr, kb.Netmag, kb.Stamag,
            kb.Amplitude, kb.Lastid, kb.Gregion,
            # Stub tables — created so every project holds the full KB Core
            # suite (CSS imports / external tools may expect them)
            kb.Affiliation, kb.Network, kb.Remark, kb.Sregion,
        ]
        with self._engine.begin() as conn:
            for tbl in tables:
                try:
                    tbl.__table__.create(conn, checkfirst=True)
                except Exception as e:
                    _dbg(1, f"analysis.db._init_schema swallowed: {e}")
        # Seed lastid counters at the table's current MAX (dialect-neutral
        # check-then-insert via the ORM; never lowers an existing counter)
        with Session(self._engine) as s:
            for name, col in [
                ("arrival",    "arid"),
                ("origin",     "orid"),
                ("event",      "evid"),
                ("wfdisc",     "wfid"),
                ("instrument", "inid"),
                ("sitechan",   "chanid"),
                ("netmag",     "magid"),
                ("amplitude",  "ampid"),
            ]:
                try:
                    mx = s.execute(sa.text(
                        f"SELECT MAX({col}) FROM {name}")).scalar() or 0
                    _bump_lastid(s, f"{name}.{col}", mx)
                except Exception as e:
                    s.rollback()
                    _dbg(1, f"analysis.db._init_schema lastid swallowed: {e}")
            s.commit()
        self._fix_assoc_schema()

    def _fix_assoc_schema(self):
        """Repair assoc tables created by old Pisces-based schemas that had an
        erroneous UNIQUE(arid) constraint.  New databases created with
        kbcore.py are correct from the start.  This repair is idempotent.
        SQLite-only (those old schemas were only ever SQLite files)."""
        if self._engine.dialect.name != 'sqlite':
            return
        try:
            with self._engine.connect() as conn:
                result = conn.execute(
                    sa.text("SELECT sql FROM sqlite_master "
                            "WHERE type='table' AND name='assoc'")
                ).fetchone()
                if result and 'UNIQUE (arid)' in result[0]:
                    conn.execute(sa.text(
                        "ALTER TABLE assoc RENAME TO assoc_old"))
                    conn.execute(sa.text("""
                        CREATE TABLE assoc (
                            arid INTEGER NOT NULL,
                            orid INTEGER NOT NULL,
                            sta VARCHAR(6), phase VARCHAR(8),
                            belief FLOAT, delta FLOAT,
                            seaz FLOAT, esaz FLOAT,
                            timeres FLOAT, timedef VARCHAR(1),
                            azres FLOAT, azdef VARCHAR(1),
                            slores FLOAT, slodef VARCHAR(1),
                            emares FLOAT, wgt FLOAT,
                            vmodel VARCHAR(15), commid INTEGER,
                            lddate DATETIME NOT NULL,
                            PRIMARY KEY (arid, orid)
                        )
                    """))
                    conn.execute(sa.text(
                        "INSERT INTO assoc SELECT * FROM assoc_old"))
                    conn.execute(sa.text("DROP TABLE assoc_old"))
                    conn.commit()
                    if _DEBUG:
                        print("  [DB] assoc schema repaired: "
                              "removed UNIQUE(arid)")
        except Exception as e:
            _dbg(1, f"analysis.db._fix_assoc_schema swallowed: {e}")

    def close(self):
        self._engine.dispose()

    def copy_contents_to(self, dest: 'GWVDatabase'):
        """Copy all rows from every CSS table in *self* into *dest*.

        Used when promoting a temp in-memory DB to a file-backed project DB.
        Tables are copied in dependency order so foreign-key-like references
        (e.g. sensor → instrument) are satisfied.
        """
        _TABLES = [
            kb.Lastid, kb.Site, kb.Sitechan, kb.Instrument, kb.Sensor,
            kb.Wfdisc, kb.Wftag, kb.Origin, kb.Event, kb.Arrival,
            kb.Detection, kb.Assoc, kb.Origerr, kb.Netmag, kb.Stamag,
            kb.Amplitude, kb.Remark,
        ]
        with Session(self._engine) as src_s, Session(dest._engine) as dst_s:
            for tbl in _TABLES:
                rows = src_s.query(tbl).all()
                for row in rows:
                    d = {c.key: getattr(row, c.key)
                         for c in tbl.__table__.columns}
                    try:
                        dst_s.merge(tbl(**d))
                    except Exception as e:
                        _dbg(1, f"copy_contents_to {tbl.__tablename__}: {e}")
            dst_s.commit()

    # ── Metadata: site ────────────────────────────────────────────────────────

    def has_min_metadata(self) -> bool:
        """Return True if ≥1 site row with non-null lat/lon and ≥1 sitechan row."""
        with Session(self._engine) as s:
            n_site = s.query(kb.Site).filter(
                kb.Site.lat.isnot(None),
                kb.Site.lon.isnot(None),
            ).count()
            if n_site == 0:
                return False
            n_chan = s.query(kb.Sitechan).count()
            return n_chan > 0

    def import_site(self, rows: list[dict], insert_only: bool = False):
        """
        Bulk-upsert site rows.  Ground-truth rule: same (sta, ondate) = overwrite.
        rows: list of dicts with CSS site field names.

        insert_only=True — only add rows for stations not already present;
        never overwrite existing rows.  Used for SAC-header-derived rows,
        which carry only coordinates plus placeholder refsta/statype/staname
        and must not clobber analyst edits (e.g. refsta set for an array).
        """
        with Session(self._engine) as s:
            for r in rows:
                self._upsert_site_s(s, r, insert_only)
            s.commit()

    @staticmethod
    def _upsert_site_s(s, r: dict, insert_only: bool = False):
        r = _coerce_lddate(r)
        if insert_only:
            # SAC ondate derives from trace starttime, so match by
            # sta alone — a different-day load must not add a
            # duplicate row shadowing an analyst-edited one.
            if s.query(kb.Site).filter_by(sta=r['sta']).first():
                if _DEBUG: print(f"  [DB] site SKIP (insert_only) {r['sta']}")
                return
        existing = s.query(kb.Site).filter_by(
            sta=r['sta'], ondate=r['ondate']
        ).first()
        if existing:
            if _DEBUG: print(f"  [DB] site UPDATE {r['sta']} ondate={r['ondate']}")
            for k, v in r.items():
                setattr(existing, k, v)
        else:
            if _DEBUG: print(f"  [DB] site INSERT {r['sta']} ondate={r.get('ondate')} lat={r.get('lat')} lon={r.get('lon')}")
            s.add(kb.Site(**r))
            s.flush()

    def import_sitechan(self, rows: list[dict], insert_only: bool = False):
        """Bulk-upsert sitechan rows (same sta+chan+ondate = overwrite,
        keeping the existing chanid).  New rows always get a fresh chanid
        from the ID counter — a chanid carried in from a file is never used
        as the key (see import_css_tables for the old → new remap).

        insert_only=True — never overwrite existing rows (SAC-header source).
        """
        with Session(self._engine) as s:
            for r in rows:
                self._upsert_sitechan_s(s, r, insert_only)
            s.commit()

    @staticmethod
    def _upsert_sitechan_s(s, r: dict, insert_only: bool = False) -> int:
        """Upsert one sitechan row in session *s*; returns its chanid in the
        project (existing row's on a match, else a new one)."""
        r_clean = {k: v for k, v in r.items() if k in _VALID_SITECHAN_KEYS}
        r_clean['lddate'] = datetime.utcnow()   # always datetime; never float
        r_clean.pop('chanid', None)             # never a key from outside
        if insert_only:
            # Match by sta+chan alone (SAC ondate is load-dependent)
            ex = s.query(kb.Sitechan).filter_by(
                sta=r_clean['sta'], chan=r_clean['chan']).first()
            if ex:
                if _DEBUG: print(f"  [DB] sitechan SKIP (insert_only) {r_clean['sta']}.{r_clean['chan']}")
                return int(ex.chanid)
        existing = s.query(kb.Sitechan).filter_by(
            sta=r_clean['sta'], chan=r_clean['chan'],
            ondate=r_clean.get('ondate', -1)
        ).first()
        if existing:
            if _DEBUG: print(f"  [DB] sitechan UPDATE {r_clean['sta']}.{r_clean['chan']} ondate={r_clean.get('ondate')}")
            for k, v in r_clean.items():
                setattr(existing, k, v)
            return int(existing.chanid)
        r_clean['chanid'] = _next_id(s, 'sitechan', 'chanid')
        if _DEBUG: print(f"  [DB] sitechan INSERT {r_clean['sta']}.{r_clean['chan']} ondate={r_clean.get('ondate')} chanid={r_clean['chanid']}")
        s.add(kb.Sitechan(**r_clean))
        s.flush()
        return int(r_clean['chanid'])

    def import_sensor(self, rows: list[dict]):
        """Bulk-upsert sensor rows by their key (sta, chan, time, endtime).
        Used for single-row inserts from the Metadata dialog; file imports
        go through import_css_tables (inid/chanid remapped)."""
        with Session(self._engine) as s:
            for r in rows:
                self._upsert_sensor_s(s, r)
            s.commit()

    @staticmethod
    def _upsert_sensor_s(s, r: dict):
        r = _coerce_lddate(r)
        existing = s.query(kb.Sensor).filter_by(
            sta=r['sta'], chan=r['chan'],
            time=r.get('time', -9999999999.999)
        ).first()
        if existing:
            if _DEBUG: print(f"  [DB] sensor UPDATE {r['sta']}.{r['chan']}")
            for k, v in r.items():
                if k in ('sta', 'chan', 'time', 'endtime'):
                    continue                     # never rewrite the key
                if k in ('inid', 'chanid') and (v is None or v <= 0) \
                        and (getattr(existing, k) or -1) > 0:
                    continue                     # never drop a valid link
                setattr(existing, k, v)
        else:
            if _DEBUG: print(f"  [DB] sensor INSERT {r['sta']}.{r['chan']} inid={r.get('inid')}")
            s.add(kb.Sensor(**r))
            s.flush()

    def import_instrument(self, rows: list[dict]):
        """Insert instrument rows (Metadata dialog "add row").  A row whose
        inid is unset or already taken gets a new inid from the counter; an
        existing row is NEVER overwritten here (edits go through
        update_instrument).  File imports go through import_css_tables.
        Returns the inid assigned to each row."""
        out = []
        with Session(self._engine) as s:
            for r in rows:
                r = _coerce_lddate(
                    {k: v for k, v in r.items()
                     if k in {c.key for c in kb.Instrument.__table__.columns}})
                inid = r.get('inid')
                try:
                    inid = int(inid)
                except (TypeError, ValueError):
                    inid = -1
                if inid <= 0 or s.get(kb.Instrument, inid) is not None:
                    inid = _next_id(s, 'instrument', 'inid')
                else:
                    _bump_lastid(s, 'instrument.inid', inid)
                r['inid'] = inid
                if _DEBUG: print(f"  [DB] instrument INSERT inid={inid} insname={r.get('insname')} dfile={r.get('dfile')}")
                s.add(kb.Instrument(**r))
                s.flush()
                out.append(inid)
            s.commit()
        return out

    def populate_instrument_sensor_from_inventory(
            self, inventory, project_dir: str = None,
            allowed_sta_chans: set = None,
            tombstones: set = None) -> int:
        """
        Write instrument + sensor rows from an ObsPy Inventory.

        Rules:
          - Channels not in allowed_sta_chans (no wfdisc row — e.g. HHZ/LHZ
            returned by an FDSN search when only BHZ was downloaded) or in
            tombstones are skipped entirely: no XML, no rows.  Otherwise the
            StationXML response file in <project_dir>/responses/ is always
            written/overwritten, even when the sensor row already exists.
          - project_dir=None (no project open): rows only — dir/dfile stay
            '-' and are backfilled on the next call with a project_dir
            (project save), which also heals a missing chanid.
          - Skip sensor/instrument row *insertion* if the sensor row already
            exists.
          - instype derived from SEED instrument code:
              char[1] == 'D' (pressure) → 'infr', otherwise → 'seis'
          - ncalib = 1 / overall_sensitivity  (physical unit per count)
          - ncalper = 1 / calibration_frequency  (seconds)

        Returns the number of new sensor rows inserted.
        """
        import os
        resp_dir = None
        if project_dir:
            resp_dir = os.path.join(project_dir, "responses")
            os.makedirs(resp_dir, exist_ok=True)

        inserted = 0
        with Session(self._engine) as s:
            from ..datasources.wfdisc_source import pack_chan_loc
            for network in inventory.networks:
                for station in network.stations:
                    # Co-located sensors (same channel code at several
                    # locations) get sensor rows under the loc-packed chan
                    # (BHZ00/BHZ10) — the same name as their sitechan rows
                    # (metadata.inventory_to_css_rows) — so neither is
                    # skipped as "exists" and deletes cascade to the right row
                    _locs = {}
                    for _c in station.channels:
                        _locs.setdefault(_c.code, set()).add(
                            (_c.location_code or '').strip())
                    for channel in station.channels:
                        sta  = station.code
                        chan = channel.code
                        loc  = channel.location_code or ''
                        css_chan = (pack_chan_loc(chan, loc)
                                    if len(_locs.get(chan, ())) > 1 else chan)

                        t0 = (float(channel.start_date)
                              if channel.start_date else -9999999999.999)
                        t1 = (float(channel.end_date)
                              if channel.end_date  else  9999999999.999)

                        # Existing sensor: same key, or — following chanid —
                        # a row already linked to this channel's sitechan
                        # epoch under another name (e.g. an old plain BHN
                        # row for what is now BHN00): never a duplicate.
                        _cid0, _ = _resolve_chanid(
                            _sitechan_index(s, [sta]), sta, css_chan,
                            (t0, t1), loc)
                        sensor_row = s.query(kb.Sensor).filter_by(
                                sta=sta, chan=css_chan, time=t0).first()
                        if sensor_row is None and _cid0 > 0:
                            sensor_row = s.query(kb.Sensor).filter_by(
                                sta=sta, chanid=_cid0, time=t0).first()
                        sensor_exists = sensor_row is not None

                        # Skip channels that have no waveform in the project
                        # (inventory from an FDSN/bulletin search covers more
                        # than what was downloaded) or that the user deleted
                        # this session — BEFORE writing any XML, so dead
                        # channels don't accumulate in responses/ and get
                        # resurrected on the next project load.
                        if allowed_sta_chans is not None and (sta, chan) not in allowed_sta_chans:
                            if _DEBUG:
                                print(f"  [INV] populate: {sta}.{chan} not in wfdisc — skipping")
                            continue
                        if tombstones and ((sta, css_chan, t0) in tombstones
                                           or (sta, chan, t0) in tombstones):
                            if _DEBUG:
                                print(f"  [INV] populate: {sta}.{chan} in tombstones — skipping")
                            continue

                        # Write/overwrite the StationXML file so that a
                        # freshly-fetched response lands in the project even
                        # when the sensor row already exists.  Skipped when
                        # no project is open (rows only).
                        resp_ddir  = '-'
                        resp_dfile = '-'
                        if resp_dir is not None:
                            xml_fname = f"{network.code}.{sta}.{loc}.{chan}.xml"
                            xml_path  = os.path.join(resp_dir, xml_fname)
                            try:
                                sub = inventory.select(
                                    network=network.code, station=sta,
                                    location=loc, channel=chan)
                                if sub.networks:
                                    sub.write(xml_path, format="STATIONXML")
                                    resp_ddir  = resp_dir
                                    resp_dfile = xml_fname
                            except Exception as e:
                                _dbg(1, f"analysis.db.populate_instrument_sensor_from_inventory swallowed: {e}")

                        if sensor_exists:
                            # Backfill: rows created without a project carry
                            # dir/dfile='-' (and possibly chanid=-1) — patch
                            # them now that the XML file exists.
                            if resp_dfile != '-' and sensor_row.inid is not None:
                                inst = s.query(kb.Instrument).filter_by(
                                    inid=sensor_row.inid).first()
                                if inst is not None and (
                                        inst.dir != resp_ddir
                                        or inst.dfile != resp_dfile):
                                    inst.dir   = resp_ddir
                                    inst.dfile = resp_dfile
                                    if _DEBUG:
                                        print(f"  [INV] populate: backfilled dir/dfile for inid={inst.inid} → {resp_dfile}")
                            if sensor_row.chanid in (None, -1):
                                _cid, _ = _resolve_chanid(
                                    _sitechan_index(s, [sta]), sta,
                                    css_chan, (t0, t1), loc)
                                if _cid > 0:
                                    sensor_row.chanid = _cid
                            if _DEBUG:
                                print(f"  [INV] populate: {sta}.{chan} sensor row exists — skipping insert")
                            continue

                        # instype from SEED instrument code (channel[1])
                        from ..constants import is_pressure_chan
                        instype   = 'infr' if is_pressure_chan(chan) else 'seis'
                        band_code = chan[0] if chan else '-'

                        # Calibration from overall sensitivity
                        ncalib  = -1.0
                        ncalper = -1.0
                        if (channel.response and
                                channel.response.instrument_sensitivity):
                            sens = channel.response.instrument_sensitivity
                            if sens.value and sens.value != 0:
                                ncalib = 1.0 / sens.value
                            if sens.frequency and sens.frequency != 0:
                                ncalper = 1.0 / sens.frequency

                        # Instrument name from sensor description
                        insname = (channel.sensor.description[:50]
                                   if channel.sensor and channel.sensor.description
                                   else f"{network.code}.{sta}.{chan}")

                        # Reuse an existing instrument row only if it IS this
                        # instrument — the one shared rule (_find_instrument):
                        # name, type, resolved response file, calibration.
                        inid = None
                        _inst_new = False
                        # No response file yet (no project open): never
                        # share — the later dir/dfile backfill is per sensor
                        # and would point a shared row at one station's XML.
                        ex = (_find_instrument(s, {
                            'insname': insname, 'instype': instype,
                            'dir': resp_ddir, 'dfile': resp_dfile,
                            'samprate': channel.sample_rate or -1.0,
                            'ncalib': ncalib, 'ncalper': ncalper,
                            'band': band_code, 'digital': 'y',
                            'rsptype': None})
                              if resp_dfile not in (None, '', '-') else None)
                        if ex:
                            inid = ex.inid
                            if _DEBUG:
                                print(f"  [INV] populate: reusing instrument inid={inid} for {sta}.{chan}")
                        if inid is None:
                            inid = _next_id(s, 'instrument', 'inid')
                            try:
                                # SAVEPOINT: a failed insert rolls back only
                                # this row, not all prior uncommitted work.
                                with s.begin_nested():
                                    s.add(kb.Instrument(
                                        inid     = inid,
                                        insname  = insname,
                                        instype  = instype,
                                        band     = band_code,
                                        digital  = 'y',
                                        samprate = channel.sample_rate or -1.0,
                                        ncalib   = ncalib,
                                        ncalper  = ncalper,
                                        dir      = resp_ddir,
                                        dfile    = resp_dfile,
                                        lddate   = _now_lddate(),
                                    ))
                                    s.flush()
                                _inst_new = True
                                if _DEBUG:
                                    print(f"  [INV] populate: created instrument inid={inid} ncalib={ncalib:.4g} xml={resp_dfile}")
                            except Exception as _ie:
                                print(f"  [INV] populate: instrument insert failed for {sta}.{chan}: {_ie}")
                                continue

                        # chanid: the one rule (sta + CSS chan + epoch
                        # overlap); -1 when none or ambiguous
                        chanid, _ = _resolve_chanid(
                            _sitechan_index(s, [sta]), sta, css_chan,
                            (t0, t1), loc)

                        try:
                            # SAVEPOINT: a failed insert rolls back only this
                            # row, not all prior uncommitted work.
                            with s.begin_nested():
                                s.add(kb.Sensor(
                                    sta     = sta,
                                    chan    = css_chan,
                                    time    = t0,
                                    endtime = t1,
                                    inid    = inid,
                                    chanid  = chanid,
                                    jdate   = (_jdate(t0)
                                               if t0 > -9999999999 else -1),
                                    tshift  = 0.0,
                                    instant = 'y',
                                    lddate  = _now_lddate(),
                                ))
                                s.flush()
                            inserted += 1
                            if _DEBUG:
                                print(f"  [INV] populate: inserted sensor {sta}.{chan} inid={inid} inst_new={_inst_new}")
                        except Exception as _se:
                            print(f"  [INV] populate: sensor insert failed for {sta}.{chan}: {_se}")

            s.commit()
        return inserted

    def get_site(self, sta: str, epoch: float = None) -> dict | None:
        """Return site row for *sta* valid at *epoch* (latest if epoch=None)."""
        with Session(self._engine) as s:
            q = s.query(kb.Site).filter_by(sta=sta)
            if epoch is not None:
                jd = _jdate(epoch)
                q = q.filter(
                    kb.Site.ondate <= jd,
                    sa.or_(kb.Site.offdate == -1, kb.Site.offdate >= jd)
                )
            row = q.order_by(kb.Site.ondate.desc()).first()
            return _row_to_dict(row) if row else None

    def get_sitechan(self, sta: str, chan: str, epoch: float = None) -> dict | None:
        """Return sitechan row for *sta*/*chan* valid at *epoch*."""
        with Session(self._engine) as s:
            q = s.query(kb.Sitechan).filter_by(sta=sta, chan=chan)
            if epoch is not None:
                jd = _jdate(epoch)
                q = q.filter(
                    kb.Sitechan.ondate <= jd,
                    sa.or_(kb.Sitechan.offdate == -1, kb.Sitechan.offdate >= jd)
                )
            row = q.order_by(kb.Sitechan.ondate.desc()).first()
            return _row_to_dict(row) if row else None

    def get_sitechan_for_trace(self, sta: str, chan: str, loc: str,
                               epoch: float, wfid: int = None) -> dict | None:
        """The sitechan row a loaded trace's waveform is LINKED to (chanid):
        the trace's own wfdisc row (*wfid*, else the wfdisc row of this
        sta + chan (loc-packed or plain) covering *epoch*) → its chanid →
        that sitechan row, if its epoch covers *epoch*.  None when there is
        no link or the wfdisc rows disagree — callers then fall back to the
        name lookup."""
        from ..datasources.wfdisc_source import pack_chan_loc, split_chan_loc
        with Session(self._engine) as s:
            cids = set()
            if wfid:
                w = s.get(kb.Wfdisc, int(wfid))
                if w is not None:
                    cids.add(w.chanid)
            if not cids:
                names = list(dict.fromkeys((pack_chan_loc(chan, loc), chan)))
                for (c,) in s.query(kb.Wfdisc.chanid).filter(
                        kb.Wfdisc.sta == sta, kb.Wfdisc.chan.in_(names),
                        kb.Wfdisc.time <= epoch,
                        kb.Wfdisc.endtime >= epoch).distinct():
                    cids.add(c)
            cids.discard(None)
            if len(cids) != 1:
                return None
            cid = cids.pop()
            if cid is None or cid <= 0:
                return None
            sc = s.get(kb.Sitechan, int(cid))
            if (sc is None or sc.sta != sta
                    or split_chan_loc(sc.chan)[0] != split_chan_loc(chan)[0]
                    or not _sc_covers(sc.ondate, sc.offdate, epoch)):
                return None
            return _row_to_dict(sc)

    def get_all_sites(self) -> list[dict]:
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in s.query(kb.Site).order_by(kb.Site.sta)]
            if _DEBUG: print(f"  [DB] site READ {len(rows)} row(s): {[r['sta'] for r in rows]}")
            return rows

    def get_all_sitechans(self) -> list[dict]:
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in
                    s.query(kb.Sitechan).order_by(kb.Sitechan.sta, kb.Sitechan.chan)]
            if _DEBUG: print(f"  [DB] sitechan READ {len(rows)} row(s): {[(r['sta'],r['chan']) for r in rows]}")
            return rows

    def get_all_sensors(self) -> list[dict]:
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in
                    s.query(kb.Sensor).order_by(kb.Sensor.sta, kb.Sensor.chan)]
            if _DEBUG: print(f"  [DB] sensor READ {len(rows)} row(s): {[(r['sta'],r['chan']) for r in rows]}")
            return rows

    def get_all_instruments(self) -> list[dict]:
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in s.query(kb.Instrument)]
            if _DEBUG: print(f"  [DB] instrument READ {len(rows)} row(s): inids={[r['inid'] for r in rows]}")
            return rows

    def update_site(self, sta: str, ondate: int, fields: dict) -> bool:
        """Update individual fields on a site row. Returns False if not found."""
        with Session(self._engine) as s:
            row = s.query(kb.Site).filter_by(sta=sta, ondate=ondate).first()
            if row:
                if _DEBUG: print(f"  [DB] site UPDATE {sta} ondate={ondate} fields={list(fields)}")
                for k, v in fields.items():
                    setattr(row, k, v)
                s.commit()
                return True
            if _DEBUG: print(f"  [DB] site UPDATE miss: no row (sta={sta}, ondate={ondate})")
            return False

    def update_sitechan(self, sta: str, chan: str, ondate: int, fields: dict) -> bool:
        with Session(self._engine) as s:
            row = s.query(kb.Sitechan).filter_by(
                sta=sta, chan=chan, ondate=ondate).first()
            if row:
                if _DEBUG: print(f"  [DB] sitechan UPDATE {sta}.{chan} ondate={ondate} fields={list(fields)}")
                for k, v in fields.items():
                    setattr(row, k, v)
                s.commit()
                return True
            if _DEBUG: print(f"  [DB] sitechan UPDATE miss: no row (sta={sta}, chan={chan}, ondate={ondate})")
            return False

    def fill_sitechan_from_inventory(self, inventory, traces) -> list:
        """Orientation + depth from StationXML into sitechan.

        For each loaded trace, the sitechan row it resolves to — linked
        chanid, else loc-packed name, else plain name: the order the 3C
        tools read — gets hang / vang / edepth from the StationXML channel
        of the SAME net.sta.loc.chan covering the trace's start.  Fixes the
        rows a SAC header without CMPAZ/CMPINC produced.  Rows without a
        StationXML match are left alone; nothing is inserted.  Goes to the
        active DB (the working copy with a project open → kept on Save).
        Returns ["STA.CHAN hang a→b …", …] for the rows changed."""
        from ..datasources.wfdisc_source import pack_chan_loc
        from obspy import UTCDateTime
        changed, seen = [], set()
        for tr in traces or []:
            st_ = tr.stats
            sta, chan, loc = st_.station, st_.channel, st_.location or ''
            epoch = float(st_.starttime)
            try:
                sel = inventory.select(network=st_.network or '*', station=sta,
                                       location=loc, channel=chan,
                                       time=UTCDateTime(epoch))
            except Exception:
                continue
            ch = next((c for n in sel for s_ in n for c in s_
                       if c.azimuth is not None and c.dip is not None), None)
            if ch is None:
                continue
            row = None
            try:
                row = self.get_sitechan_for_trace(
                    sta, chan, loc, epoch, wfid=getattr(tr, '_wfid', None))
            except Exception:
                pass
            for c in dict.fromkeys((pack_chan_loc(chan, loc), chan)):
                if row:
                    break
                row = self.get_sitechan(sta, c, epoch)
            if not row:
                continue
            key = (row['sta'], row['chan'], row['ondate'])
            if key in seen:
                continue
            seen.add(key)
            # SEED dip −90 = up; CSS vang 0 = up, 90 = horizontal
            new = {'hang': float(ch.azimuth), 'vang': float(ch.dip) + 90.0}
            if ch.depth is not None:
                new['edepth'] = float(ch.depth) / 1000.0     # m → km
            diff = {k: v for k, v in new.items()
                    if row.get(k) is None or abs(float(row[k]) - v) > 1e-3}
            if not diff:
                continue
            if self.update_sitechan(row['sta'], row['chan'], row['ondate'], diff):
                changed.append(f"{row['sta']}.{row['chan']} " + " ".join(
                    f"{k} {row.get(k)}→{v:g}" for k, v in diff.items()))
        return changed

    def update_sensor(self, sta: str, chan: str, time_epoch: float, fields: dict) -> bool:
        with Session(self._engine) as s:
            row = s.query(kb.Sensor).filter_by(
                sta=sta, chan=chan, time=time_epoch).first()
            if row:
                if _DEBUG: print(f"  [DB] sensor UPDATE {sta}.{chan} fields={list(fields)}")
                for k, v in fields.items():
                    setattr(row, k, v)
                s.commit()
                return True
            if _DEBUG: print(f"  [DB] sensor UPDATE miss: no row (sta={sta}, chan={chan}, time={time_epoch})")
            return False

    def update_instrument(self, inid: int, fields: dict):
        with Session(self._engine) as s:
            row = s.query(kb.Instrument).filter_by(inid=inid).first()
            if row:
                if _DEBUG: print(f"  [DB] instrument UPDATE inid={inid} fields={list(fields)}")
                for k, v in fields.items():
                    setattr(row, k, v)
                s.commit()

    def delete_sensor(self, sta: str, chan: str, time_epoch: float):
        if _DEBUG: print(f"  [DB] sensor DELETE {sta}.{chan} time={time_epoch}")
        with Session(self._engine) as s:
            s.query(kb.Sensor).filter_by(sta=sta, chan=chan, time=time_epoch).delete()
            s.commit()

    def get_sta_chan_by_inid(self, inid: int) -> list[tuple[str, str]]:
        """Return all (sta, chan) pairs from the sensor table that reference inid."""
        with Session(self._engine) as s:
            rows = s.query(kb.Sensor.sta, kb.Sensor.chan).filter_by(inid=inid).all()
            return [(r.sta, r.chan) for r in rows]

    def delete_instrument(self, inid: int):
        if _DEBUG: print(f"  [DB] instrument DELETE inid={inid}")
        with Session(self._engine) as s:
            s.query(kb.Instrument).filter_by(inid=inid).delete()
            s.commit()

    def delete_site(self, sta: str, ondate: int):
        if _DEBUG: print(f"  [DB] site DELETE {sta} ondate={ondate}")
        with Session(self._engine) as s:
            s.query(kb.Site).filter_by(sta=sta, ondate=ondate).delete()
            s.commit()

    def delete_sitechan(self, sta: str, chan: str, ondate: int):
        if _DEBUG: print(f"  [DB] sitechan DELETE {sta}.{chan} ondate={ondate}")
        with Session(self._engine) as s:
            s.query(kb.Sitechan).filter_by(
                sta=sta, chan=chan, ondate=ondate).delete()
            s.commit()

    def get_array_elements(self, refsta: str) -> list[dict]:
        """Sitechan rows of every element of array *refsta*.  Array
        membership is site.refsta (sitechan has no refsta column)."""
        with Session(self._engine) as s:
            stas = [r.sta for r in s.query(kb.Site).filter_by(refsta=refsta)]
            if not stas:
                return []
            rows = s.query(kb.Sitechan).filter(kb.Sitechan.sta.in_(stas)).all()
            return [_row_to_dict(r) for r in rows]

    def is_array(self, sta: str) -> bool:
        """True if the site table marks this station as an array (statype='ar')."""
        with Session(self._engine) as s:
            row = s.query(kb.Site).filter_by(sta=sta, statype='ar').first()
            return row is not None

    # ── Waveforms: wfdisc ─────────────────────────────────────────────────────

    def register_waveform(self, sta: str, chan: str, t0: float, t1: float,
                          nsamp: int, samprate: float,
                          filepath: str, calib: float = 1.0,
                          datatype: str = 'sac') -> int:
        """
        Insert a wfdisc row pointing to *filepath*.
        Returns the new wfid.
        """
        directory = os.path.dirname(os.path.abspath(filepath))
        filename  = os.path.basename(filepath)
        with Session(self._engine) as s:
            wfid = _next_id(s, 'wfdisc', 'wfid')
            row  = kb.Wfdisc(
                sta      = sta,
                chan     = chan,
                time     = t0,
                wfid     = wfid,
                chanid   = -1,
                jdate    = _jdate(t0),
                endtime  = t1,
                nsamp    = nsamp,
                samprate = samprate,
                calib    = calib,
                calper   = -1.0,
                instype  = '-',
                segtype  = 'o',
                datatype = datatype,
                clip     = 'n',
                dir      = directory,
                dfile    = filename,
                foff     = 0,
                commid   = -1,
                lddate   = _now_lddate(),
            )
            s.add(row)
            s.commit()
            return wfid

    def get_wfdisc_rows(self, sta: str = None, chan: str = None,
                        t0: float = None, t1: float = None) -> list[dict]:
        """Query wfdisc with optional sta/chan/time filters."""
        with Session(self._engine) as s:
            q = s.query(kb.Wfdisc)
            if sta:
                q = q.filter_by(sta=sta)
            if chan:
                q = q.filter_by(chan=chan)
            if t0 is not None:
                q = q.filter(kb.Wfdisc.endtime >= t0)
            if t1 is not None:
                q = q.filter(kb.Wfdisc.time <= t1)
            rows = [_row_to_dict(r) for r in q.order_by(kb.Wfdisc.time)]
            if _DEBUG: print(f"  [DB] wfdisc READ {len(rows)} row(s): {[(r['sta'],r['chan']) for r in rows]}")
            return rows

    def add_wftags(self, tagname: str, pairs: list) -> int:
        """Upsert wftag rows.  *pairs* = [(tagid, wfid), ...] — e.g.
        tagname='orid' links each wfdisc row to the origin it was cut for.
        Returns the number of NEW rows written."""
        n_new = 0
        with Session(self._engine) as s:
            for tagid, wfid in pairs:
                tagid, wfid = int(tagid), int(wfid)
                if tagid <= 0 or wfid <= 0:
                    continue
                existing = (s.query(kb.Wftag)
                            .filter_by(tagname=tagname, tagid=tagid,
                                       wfid=wfid).first())
                if existing:
                    continue
                s.add(kb.Wftag(tagname=tagname, tagid=tagid, wfid=wfid,
                               lddate=_now_lddate()))
                n_new += 1
            s.commit()
        if _DEBUG and n_new:
            print(f"  [DB] wftag INSERT {n_new} row(s) tagname={tagname}")
        return n_new

    def get_wftags(self, tagname: str = None) -> list[dict]:
        """Read wftag rows as [{'tagname':…, 'tagid':…, 'wfid':…}, …].
        Filter to one *tagname* (e.g. 'orid') or None for all rows."""
        with Session(self._engine) as s:
            q = s.query(kb.Wftag)
            if tagname is not None:
                q = q.filter_by(tagname=tagname)
            rows = [_row_to_dict(r) for r in q]
            if _DEBUG:
                print(f"  [DB] wftag READ {len(rows)} row(s) "
                      f"tagname={tagname or '*'}")
            return rows

    def clear_wftags(self, tagname: str) -> int:
        """Delete every wftag row with *tagname* (e.g. before relinking
        after a wfdisc rebuild).  Returns the number deleted."""
        with Session(self._engine) as s:
            n = s.query(kb.Wftag).filter_by(tagname=tagname).delete()
            s.commit()
        if _DEBUG:
            print(f"  [DB] wftag CLEAR {n} row(s) tagname={tagname}")
        return n

    def delete_wftag(self, tagname: str, tagid: int, wfid: int):
        """Delete a single wftag link row."""
        with Session(self._engine) as s:
            n = (s.query(kb.Wftag)
                 .filter_by(tagname=tagname, tagid=int(tagid),
                            wfid=int(wfid)).delete())
            s.commit()
        if _DEBUG:
            print(f"  [DB] wftag DELETE {n} row(s) "
                  f"{tagname}:{tagid}→wfid {wfid}")

    def import_wfdisc_rows(self, rows: list[dict]) -> list:
        """Bulk-upsert wfdisc rows.  Same wfid = overwrite.
        Returns the resolved wfid for each input row, in order
        (existing row's wfid on a natural-key match, else the new one).
        chanid is resolved to the project's sitechan row (an optional
        '_loc' key gives the location of the trace the row describes)."""
        return self.import_css_tables({'wfdisc': rows},
                                      fill=False)['wfids']

    @staticmethod
    def _import_wfdisc_s(s, rows: list[dict]) -> list:
        """import_wfdisc_rows body, inside session *s* (no commit).
        Rows' chanid must already be resolved by the caller."""
        _kb_cols = {
            'sta', 'chan', 'time', 'wfid', 'chanid', 'jdate', 'endtime',
            'nsamp', 'samprate', 'calib', 'calper', 'instype', 'segtype',
            'datatype', 'clip', 'dir', 'dfile', 'foff', 'commid', 'lddate',
        }
        _int_cols   = {'wfid', 'chanid', 'jdate', 'nsamp', 'foff', 'commid'}
        _float_cols = {'time', 'endtime', 'samprate', 'calib', 'calper'}

        def _coerce_row(raw: dict) -> dict:
            r = _coerce_lddate({k: v for k, v in raw.items() if k in _kb_cols})
            # Supply defaults for columns absent from flat-file dicts
            r.setdefault('chanid',  -1)
            r.setdefault('commid',  -1)
            r.setdefault('calper',  -1.0)
            # Cast numeric fields — flat-file parser leaves some as strings
            for col in _int_cols:
                if col in r:
                    try:
                        r[col] = int(r[col]) if r[col] not in (None, '') else -1
                    except (ValueError, TypeError):
                        r[col] = -1
            for col in _float_cols:
                if col in r:
                    try:
                        r[col] = float(r[col]) if r[col] not in (None, '') else -1.0
                    except (ValueError, TypeError):
                        r[col] = -1.0
            return r

        wfids = []
        for raw in rows:
            r = _coerce_row(raw)
            if r.get('wfid', -1) <= 0:
                # No wfid supplied (synthetic row from trace stats).
                # Match by natural key (sta, chan, time) to prevent
                # duplicate rows on repeated loads of the same data.
                existing = (s.query(kb.Wfdisc)
                            .filter_by(sta=r.get('sta', ''),
                                       chan=r.get('chan', ''))
                            .filter(kb.Wfdisc.time == float(r.get('time', 0.0)))
                            .first())
                if existing:
                    for k, v in r.items():
                        if k == 'chanid' and v <= 0 and (existing.chanid or -1) > 0:
                            continue             # never drop a valid link
                        if k != 'wfid' and hasattr(existing, k):
                            setattr(existing, k, v)
                    wfids.append(int(existing.wfid))
                    continue
                # New row — flush so MAX(wfid) is correct, then assign ID.
                s.flush()
                r['wfid'] = _next_id(s, 'wfdisc', 'wfid')
                s.add(kb.Wfdisc(**r))
            else:
                existing = s.query(kb.Wfdisc).filter_by(wfid=int(r['wfid'])).first()
                if existing:
                    # Same natural key (sta+chan+time) → re-import, update
                    same = (existing.sta == r.get('sta') and
                            existing.chan == r.get('chan') and
                            abs(float(existing.time or 0) -
                                float(r.get('time', 0))) < 0.001)
                    if same:
                        for k, v in r.items():
                            if k == 'chanid' and v <= 0 and (existing.chanid or -1) > 0:
                                continue         # never drop a valid link
                            if hasattr(existing, k):
                                setattr(existing, k, v)
                    else:
                        # wfid collision from a different file —
                        # assign a new wfid rather than overwriting
                        s.flush()
                        r['wfid'] = _next_id(s, 'wfdisc', 'wfid')
                        s.add(kb.Wfdisc(**r))
                else:
                    s.add(kb.Wfdisc(**r))
            wfids.append(int(r['wfid']))
        s.flush()
        return wfids

    # ── Shared CSS import (file data) ───────────────────────────────────────

    def import_css_tables(self, tables: dict, insert_only: bool = False,
                          fill: bool = True) -> dict:
        """THE import for station metadata + waveform rows from files (CSS
        flat files, companion tables next to a wfdisc, wfdisc rows).

        *tables*: {'instrument', 'sitechan', 'site', 'sensor', 'wfdisc',
        'arrival'} → row lists (any subset).  One transaction for
        instrument → sitechan → site → sensor → wfdisc:

          • instrument — matched on name + type + resolved response file +
            calibration (_find_instrument), else inserted with a NEW inid;
          • sitechan   — matched on sta/chan/ondate (keeps the project's
            chanid), else a NEW chanid;
          • the file's inid / chanid are recorded old → new and applied to
            the sensor, wfdisc and arrival rows of the same import.  An id
            not in this import is looked up in the project (sta + CSS chan +
            epoch, _resolve_chanid); no match or several → -1, reported.

        A primary key from a file is never written onto an existing row.
        *tables* must be ONE dataset (metadata.import_css_datasets groups
        files by folder + prefix) — the id maps are keyed by the file's ids.
        fill=True runs fill_chanids() afterwards.

        Event tables ('origin', 'event', 'arrival', 'assoc', 'origerr',
        'netmag', 'amplitude', 'stamag') follow the same pattern in the SAME
        transaction (_import_event_tables_s): orid / evid / arid / magid /
        ampid remapped old → new, a re-import matched on natural keys, and
        a reference to an id not in this import is skipped and reported —
        never attached by number.

        Returns {'counts', 'wfids', 'inid_map', 'chanid_map', 'orid_map',
                 'evid_map', 'arid_map', 'magid_map', 'ampid_map',
                 'unlinked': [msg], 'ambiguous': [msg], 'skipped': [msg]}.
        """
        T = {k: list(v or []) for k, v in (tables or {}).items()}
        rep = {'counts': {}, 'wfids': [], 'inid_map': {}, 'chanid_map': {},
               'orid_map': {}, 'evid_map': {}, 'arid_map': {},
               'magid_map': {}, 'ampid_map': {},
               'unlinked': [], 'ambiguous': [], 'skipped': []}
        inid_map, chanid_map = rep['inid_map'], rep['chanid_map']
        _inst_cols = {c.key for c in kb.Instrument.__table__.columns}
        _sen_cols = {c.key for c in kb.Sensor.__table__.columns}

        def _old(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return -1

        with Session(self._engine) as s:
            try:
                # ── instrument ────────────────────────────────────────────
                n = 0
                for r in T.get('instrument', ()):
                    old = _old(r.get('inid'))
                    d = _coerce_lddate({k: v for k, v in r.items()
                                        if k in _inst_cols and k != 'inid'})
                    ex = _find_instrument(s, d)
                    if ex is not None:
                        new = int(ex.inid)
                        if _DEBUG: print(f"  [DB] instrument MATCH file inid={old} → {new} ({d.get('insname')})")
                    else:
                        new = _next_id(s, 'instrument', 'inid')
                        d['inid'] = new
                        s.add(kb.Instrument(**d))
                        s.flush()
                        n += 1
                        if _DEBUG: print(f"  [DB] instrument INSERT file inid={old} → {new} ({d.get('insname')}, {d.get('dfile')})")
                    if old > 0:
                        _map_put(rep, inid_map, 'instrument inid', old, new)
                _map_finish(rep, inid_map, 'instrument inid')
                rep['counts']['instrument'] = n

                # ── sitechan ──────────────────────────────────────────────
                for r in T.get('sitechan', ()):
                    old = _old(r.get('chanid'))
                    new = self._upsert_sitechan_s(s, r, insert_only)
                    if old > 0:
                        _map_put(rep, chanid_map, 'sitechan chanid', old, new)
                _map_finish(rep, chanid_map, 'sitechan chanid')
                rep['counts']['sitechan'] = len(T.get('sitechan', ()))

                # ── site ──────────────────────────────────────────────────
                for r in T.get('site', ()):
                    self._upsert_site_s(s, r, insert_only)
                rep['counts']['site'] = len(T.get('site', ()))

                s.flush()
                stas = {str(r.get('sta', '')).strip()
                        for k in ('sensor', 'wfdisc', 'arrival')
                        for r in T.get(k, ())}
                idx = _sitechan_index(s, stas) if stas else {}
                var = (_loc_variants(s, stas, [
                    (str(r.get('sta', '')).strip(), r.get('chan'),
                     r.get('_loc'))
                    for k in ('wfdisc', 'arrival') for r in T.get(k, ())])
                       if stas else {})

                def _link_chanid(kind, r, epoch, loc=None):
                    sta = str(r.get('sta', '')).strip()
                    chan = str(r.get('chan', '')).strip()
                    old = _old(r.get('chanid'))
                    if old > 0 and old in chanid_map:
                        return chanid_map[old]
                    cid, st = _resolve_chanid(idx, sta, chan, epoch, loc,
                                              var)
                    if st == 'ambiguous':
                        rep['ambiguous'].append(
                            f"{kind} {sta}.{chan}: several sitechan rows "
                            f"match — chanid left -1")
                    elif st == 'none' and old > 0:
                        rep['unlinked'].append(
                            f"{kind} {sta}.{chan}: file chanid {old} has no "
                            f"sitechan row — chanid -1")
                    return cid

                # ── sensor ────────────────────────────────────────────────
                for r in T.get('sensor', ()):
                    d = {k: v for k, v in r.items() if k in _sen_cols}
                    old_inid = _old(d.get('inid'))
                    if old_inid > 0 and old_inid in inid_map:
                        d['inid'] = inid_map[old_inid]
                    else:
                        if old_inid > 0:
                            rep['unlinked'].append(
                                f"sensor {d.get('sta')}.{d.get('chan')}: "
                                f"file inid {old_inid} not in this import "
                                f"— no instrument (response) linked")
                            rep['no_instrument'] = rep.get('no_instrument', 0) + 1
                        d['inid'] = -1
                    d['chanid'] = _link_chanid(
                        'sensor', d, (d.get('time'), d.get('endtime')))
                    self._upsert_sensor_s(s, d)
                rep['counts']['sensor'] = len(T.get('sensor', ()))

                # ── wfdisc ────────────────────────────────────────────────
                if T.get('wfdisc'):
                    wrows = []
                    for raw in T['wfdisc']:
                        d = dict(raw)
                        loc = d.pop('_loc', None)
                        try:
                            t = float(d.get('time'))
                        except (TypeError, ValueError):
                            t = None
                        d['chanid'] = _link_chanid('wfdisc', d, t, loc)
                        wrows.append(d)
                    rep['wfids'] = self._import_wfdisc_s(s, wrows)
                    rep['counts']['wfdisc'] = len(wrows)

                # ── event side: origin/event, arrival, assoc/origerr,
                #    netmag/amplitude/stamag — same transaction ──────────
                self._import_event_tables_s(s, T, rep, _link_chanid)
                s.commit()
            except Exception:
                s.rollback()
                raise
        if T.get('wfdisc'):
            self.deduplicate_wfdisc()


        if rep['counts'].get('origin'):
            self.fill_regions()
        if fill:
            self.fill_chanids()
        if rep['unlinked'] or rep['ambiguous'] or rep['skipped']:
            print(f"  [DB] CSS import: {len(rep['unlinked'])} unlinked, "
                  f"{len(rep['ambiguous'])} ambiguous link(s), "
                  f"{len(rep['skipped'])} row(s) skipped (reference not "
                  f"in this import)")
            for m in (rep['skipped'] + rep['unlinked']
                      + rep['ambiguous'])[:30]:
                print(f"    {m}")
        return rep

    def _import_event_tables_s(self, s, T: dict, rep: dict, link_chanid):
        """Event-side half of import_css_tables, inside session *s*.

        Order: origin → event (prefor remapped) → arrival → assoc, origerr
        → netmag, amplitude → stamag.  Natural keys for a re-import:
          arrival   sta + chan + time + iphase
          origin    time + lat + lon + depth + auth (with tolerance)
          assoc     mapped (arid, orid)
          origerr   mapped orid
          netmag    mapped orid + magtype + auth
          amplitude mapped arid + amptype + time
          stamag    mapped (magid, sta, arid)
        A reference (orid, arid, magid, …) to an id that is not in this
        import is never attached by number: the row is skipped and listed
        in rep['skipped'].  A primary key from the file is never written."""
        om, em, am = rep['orid_map'], rep['evid_map'], rep['arid_map']
        mm, pm = rep['magid_map'], rep['ampid_map']
        cnt = rep['counts']

        def _i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return -1

        def _f(v, na=None):
            try:
                return float(v)
            except (TypeError, ValueError):
                return na

        def _g(r, k, na):
            v = r.get(k)
            return v if v not in (None, '') else na

        def _ref(r, col, mp):
            """Remapped id for column *col*: -1 when the file had none,
            None when the file's id is not in this import (no message —
            the caller records 'skipped' or 'unlinked')."""
            old = _i(r.get(col))
            if old <= 0:
                return -1
            return mp.get(old)

        def _skip(kind, r, col):
            rep['skipped'].append(
                f"{kind} ({r.get('sta') or ''}): {col} {_i(r.get(col))} "
                f"not in this import — row skipped")

        def _need(kind, r, col, mp):
            """Required reference: remapped id, or None after recording the
            skip (missing or not in this import)."""
            v = _ref(r, col, mp)
            if v is None or v <= 0:
                _skip(kind, r, col)
                return None
            return v

        def _opt(kind, r, col, mp):
            """Optional reference kept on the row: remapped id, else -1 —
            reported as 'unlinked' when the file had an id we can't map."""
            v = _ref(r, col, mp)
            if v is None:
                rep['unlinked'].append(
                    f"{kind} ({r.get('sta') or ''}): {col} "
                    f"{_i(r.get(col))} not in this import — set to -1")
                return -1
            return v

        # ── origin (+ stub event rows) ────────────────────────────────────
        _magrefs = {}          # new orid → file mbid/msid/mlid (remap later)
        n = 0
        for r in T.get('origin', ()):
            old_o, old_e = _i(r.get('orid')), _i(r.get('evid'))
            t = _f(r.get('time'), 0.0)
            lat, lon = _f(r.get('lat'), -999.0), _f(r.get('lon'), -999.0)
            dep = _f(r.get('depth'), -999.0)
            auth = (r.get('auth') or 'imported')[:15]
            ex = (s.query(kb.Origin)
                  .filter(kb.Origin.time.between(t - 0.0015, t + 0.0015),
                          kb.Origin.lat.between(lat - 1e-4, lat + 1e-4),
                          kb.Origin.lon.between(lon - 1e-4, lon + 1e-4),
                          kb.Origin.depth.between(dep - 1e-3, dep + 1e-3),
                          kb.Origin.auth == auth).first())
            if ex is not None:
                if old_o > 0:
                    _map_put(rep, om, 'origin orid', old_o, int(ex.orid))
                if old_e > 0:
                    # several origins may share one file evid — but they
                    # must all land on ONE project event
                    _map_put(rep, em, 'event evid', old_e, int(ex.evid))
                continue
            orid = _next_id(s, 'origin', 'orid')
            if old_e > 0 and old_e in em:
                evid = em[old_e]
            else:
                evid = _next_id(s, 'event', 'evid')
                s.add(kb.Event(evid=evid, evname='-', prefor=orid,
                               auth=auth, commid=-1, lddate=_now_lddate()))
                if old_e > 0:
                    _map_put(rep, em, 'event evid', old_e, evid)
                rep.setdefault('_new_evids', set()).add(evid)
            s.add(kb.Origin(
                lat=lat, lon=lon, depth=dep, time=t, orid=orid, evid=evid,
                jdate=_jdate(t), nass=_i(_g(r, 'nass', -1)),
                ndef=_i(_g(r, 'ndef', -1)), ndp=-1, grn=-1, srn=-1,
                etype=r.get('etype', '-') or '-', depdp=-1.0, dtype='-',
                mb=_f(r.get('mb'), -999.0) or -999.0, mbid=-1,
                ms=_f(r.get('ms'), -999.0) or -999.0, msid=-1,
                ml=_f(r.get('ml'), -999.0) or -999.0, mlid=-1,
                algorithm=(r.get('algorithm') or '-')[:15], auth=auth,
                commid=-1, lddate=_now_lddate()))
            s.flush()
            if old_o > 0:
                _map_put(rep, om, 'origin orid', old_o, orid)
            _magrefs[orid] = {c: _i(r.get(c)) for c in ('mbid', 'msid', 'mlid')}
            n += 1
        _map_finish(rep, om, 'origin orid')
        _map_finish(rep, em, 'event evid')
        if T.get('origin'):
            cnt['origin'] = n

        # ── event: evname / prefor — only on events THIS import created ──
        n = 0
        new_ev = rep.get('_new_evids', set())
        _ev_seen = set()
        for r in T.get('event', ()):
            old_e = _i(r.get('evid'))
            old_p = _i(r.get('prefor'))
            if old_e > 0:
                if old_e in _ev_seen:     # two event rows, one evid
                    rep.setdefault('_conflicts', {}) \
                       .setdefault('event evid', set()).add(old_e)
                    continue
                _ev_seen.add(old_e)
            prefor = om.get(old_p) if old_p > 0 else None
            if old_p > 0 and prefor is None:
                rep['unlinked'].append(            # event kept, no prefor
                    f"event {old_e}: prefor {old_p} not in this import — "
                    f"preferred origin not set")
            evid = em.get(old_e)
            if evid is None:
                # no origin of this import names it — a new event, unless
                # an existing event already prefers the same (mapped) origin
                ex = (s.query(kb.Event).filter_by(prefor=prefor).first()
                      if prefor else None)
                if ex is not None:
                    if old_e > 0:
                        _map_put(rep, em, 'event evid', old_e, int(ex.evid))
                    continue
                evid = _next_id(s, 'event', 'evid')
                s.add(kb.Event(evid=evid, evname=(r.get('evname') or '-')[:32],
                               prefor=prefor or -1,
                               auth=(r.get('auth') or 'imported')[:15],
                               commid=-1, lddate=_now_lddate()))
                s.flush()
                if old_e > 0:
                    _map_put(rep, em, 'event evid', old_e, evid)
                n += 1
                continue
            if evid in new_ev:
                row = s.get(kb.Event, evid)
                if row is not None:
                    row.evname = (r.get('evname') or row.evname or '-')[:32]
                    if prefor:
                        row.prefor = prefor
                    if r.get('auth'):
                        row.auth = r['auth'][:15]
                    n += 1
            # an event that existed before this import is never rewritten
        _map_finish(rep, em, 'event evid')
        if T.get('event'):
            cnt['event'] = n

        # ── arrival ───────────────────────────────────────────────────────
        n = 0
        for r in T.get('arrival', ()):
            old_a = _i(r.get('arid'))
            sta = str(r.get('sta', '') or '').strip()
            chan = str(r.get('chan', '') or '-').strip()
            t = round(_f(r.get('time'), 0.0), 3)
            iph = str(r.get('iphase', '') or '?').strip()
            ex = (s.query(kb.Arrival)
                  .filter(kb.Arrival.sta == sta, kb.Arrival.chan == chan,
                          kb.Arrival.iphase == iph,
                          kb.Arrival.time.between(t - 0.0015, t + 0.0015))
                  .first())
            if ex is not None:
                if old_a > 0:
                    _map_put(rep, am, 'arrival arid', old_a, int(ex.arid))
                continue
            arid = _next_id(s, 'arrival', 'arid')
            cid = link_chanid('arrival', r, t)
            s.add(kb.Arrival(
                sta=sta, time=t, arid=arid, jdate=_jdate(t), stassid=-1,
                chanid=cid, chan=chan, iphase=iph,
                stype=r.get('stype', '-') or '-',
                deltim=_f(r.get('deltim'), -1.0) or -1.0,
                azimuth=_f(r.get('azimuth'), -1.0) or -1.0,
                delaz=_f(r.get('delaz'), -1.0) or -1.0,
                slow=_f(r.get('slow'), -1.0) or -1.0,
                delslo=_f(r.get('delslo'), -1.0) or -1.0,
                ema=_f(r.get('ema'), -1.0), rect=_f(r.get('rect'), -1.0),
                amp=_f(r.get('amp'), -1.0) or -1.0,
                per=_f(r.get('per'), -1.0), logat=-999.0,
                clip=r.get('clip', 'n') or 'n', fm=r.get('fm', '-') or '-',
                snr=_f(r.get('snr'), -1.0) or -1.0,
                qual=r.get('qual', '-') or '-',
                auth=(r.get('auth') or 'imported')[:15], commid=-1,
                lddate=_now_lddate()))
            s.flush()
            if old_a > 0:
                _map_put(rep, am, 'arrival arid', old_a, arid)
            n += 1
        _map_finish(rep, am, 'arrival arid')
        if T.get('arrival'):
            cnt['arrival'] = n

        # ── assoc ─────────────────────────────────────────────────────────
        n = 0
        for r in T.get('assoc', ()):
            arid = _need('assoc', r, 'arid', am)
            orid = _need('assoc', r, 'orid', om) if arid is not None else None
            if arid is None or orid is None:
                continue
            if s.query(kb.Assoc).filter_by(arid=arid, orid=orid).first():
                continue
            s.add(kb.Assoc(
                arid=arid, orid=orid, sta=r.get('sta', '-') or '-',
                phase=r.get('phase', '-') or '-',
                belief=_g(r, 'belief', -1.0), delta=_g(r, 'delta', -1.0),
                seaz=_g(r, 'seaz', -1.0), esaz=_g(r, 'esaz', -1.0),
                timeres=_g(r, 'timeres', -999.0),
                timedef=r.get('timedef', '-') or '-',
                azres=_g(r, 'azres', -999.0),
                azdef=r.get('azdef', '-') or '-',
                slores=_g(r, 'slores', -999.0),
                slodef=r.get('slodef', '-') or '-',
                emares=_g(r, 'emares', -999.0), wgt=_g(r, 'wgt', -1.0),
                vmodel=r.get('vmodel', '-') or '-', commid=-1,
                lddate=_now_lddate()))
            s.flush()
            n += 1
        if T.get('assoc'):
            cnt['assoc'] = n

        # ── origerr ───────────────────────────────────────────────────────
        n = 0
        for r in T.get('origerr', ()):
            orid = _need('origerr', r, 'orid', om)
            if orid is None or s.get(kb.Origerr, orid) is not None:
                continue
            s.add(kb.Origerr(
                orid=orid,
                **{k: _g(r, k, -1.0) for k in (
                    'sxx', 'syy', 'szz', 'stt', 'sxy', 'sxz', 'syz', 'stx',
                    'sty', 'stz', 'sdobs', 'smajax', 'sminax', 'strike',
                    'sdepth', 'stime')},
                conf=_g(r, 'conf', 0.0), commid=-1, lddate=_now_lddate()))
            s.flush()
            n += 1
        if T.get('origerr'):
            cnt['origerr'] = n

        # ── netmag ────────────────────────────────────────────────────────
        n = 0
        for r in T.get('netmag', ()):
            old_m = _i(r.get('magid'))
            orid = _ref(r, 'orid', om)
            if orid is None:                  # names an origin not imported
                _skip('netmag', r, 'orid')
                continue
            evid = _opt('netmag', r, 'evid', em)
            mtype = r.get('magtype', '-') or '-'
            auth = (r.get('auth') or 'imported')[:15]
            # re-import key: mapped orid + magtype + auth; an event-level
            # magnitude (no orid) on evid + magtype + auth
            if orid > 0:
                ex = s.query(kb.Netmag).filter_by(orid=orid, magtype=mtype,
                                                  auth=auth).first()
            elif evid > 0:
                ex = s.query(kb.Netmag).filter_by(orid=-1, evid=evid,
                                                  magtype=mtype,
                                                  auth=auth).first()
            else:
                ex = None
            if ex is not None:
                if old_m > 0:
                    _map_put(rep, mm, 'netmag magid', old_m, int(ex.magid))
                continue
            magid = _next_id(s, 'netmag', 'magid')
            s.add(kb.Netmag(
                magid=magid, net=r.get('net', '-') or '-', orid=orid,
                evid=evid, magtype=mtype, nsta=_i(_g(r, 'nsta', -1)),
                magnitude=_g(r, 'magnitude', -999.0),
                uncertainty=_g(r, 'uncertainty', -999.0), auth=auth,
                commid=-1, lddate=_now_lddate()))
            s.flush()
            if old_m > 0:
                _map_put(rep, mm, 'netmag magid', old_m, magid)
            n += 1
        _map_finish(rep, mm, 'netmag magid')
        if T.get('netmag'):
            cnt['netmag'] = n

        # origin.mbid / msid / mlid → this import's netmag rows
        for orid, refs in _magrefs.items():
            row = s.get(kb.Origin, orid)
            if row is None:
                continue
            for col, old in refs.items():
                if old > 0:
                    new = mm.get(old)
                    if new is None:
                        rep['unlinked'].append(
                            f"origin {orid}: {col} {old} not in this import "
                            f"— set to -1")
                    setattr(row, col, new if new is not None else -1)
        s.flush()

        # ── amplitude ─────────────────────────────────────────────────────
        n = 0
        for r in T.get('amplitude', ()):
            old_p = _i(r.get('ampid'))
            arid = _ref(r, 'arid', am)
            if arid is None:                  # names an arrival not imported
                _skip('amplitude', r, 'arid')
                continue
            atype = r.get('amptype', '-') or '-'
            at = _g(r, 'time', -9999999999.0)
            achan = r.get('chan', '-') or '-'
            # re-import key: mapped arid + amptype + time; an amplitude
            # without an arrival on chan + amptype + time
            ex = (s.query(kb.Amplitude)
                  .filter(kb.Amplitude.arid == arid,
                          kb.Amplitude.amptype == atype,
                          kb.Amplitude.time.between(at - 0.0015, at + 0.0015))
                  .filter(kb.Amplitude.chan == achan if arid <= 0 else sa.true())
                  .first())
            if ex is not None:
                if old_p > 0:
                    _map_put(rep, pm, 'amplitude ampid', old_p, int(ex.ampid))
                continue
            ampid = _next_id(s, 'amplitude', 'ampid')
            s.add(kb.Amplitude(
                ampid=ampid, arid=arid, parid=-1,
                chan=r.get('chan', '-') or '-', amp=_g(r, 'amp', -1.0),
                per=_g(r, 'per', -1.0), snr=_g(r, 'snr', -1.0),
                amptime=_g(r, 'amptime', -9999999999.0), time=at,
                duration=_g(r, 'duration', -1.0),
                deltaf=_g(r, 'deltaf', -1.0), amptype=atype,
                units=r.get('units', '-') or '-',
                clip=r.get('clip', '-') or '-',
                inarrival=r.get('inarrival', '-') or '-',
                auth=(r.get('auth') or 'imported')[:15],
                lddate=_now_lddate()))
            s.flush()
            if old_p > 0:
                _map_put(rep, pm, 'amplitude ampid', old_p, ampid)
            n += 1
        _map_finish(rep, pm, 'amplitude ampid')
        if T.get('amplitude'):
            cnt['amplitude'] = n

        # ── stamag ────────────────────────────────────────────────────────
        n = 0
        for r in T.get('stamag', ()):
            sta = r.get('sta')
            if not sta:
                continue
            magid = _need('stamag', r, 'magid', mm)
            if magid is None:
                continue
            arid = _ref(r, 'arid', am)
            if arid is None:                  # names an arrival not imported
                _skip('stamag', r, 'arid')
                continue
            ampid = _opt('stamag', r, 'ampid', pm)
            orid = _opt('stamag', r, 'orid', om)
            evid = _opt('stamag', r, 'evid', em)
            if s.query(kb.Stamag).filter_by(magid=magid, sta=sta,
                                            arid=arid).first():
                continue
            s.add(kb.Stamag(
                magid=magid, ampid=ampid, sta=sta, arid=arid, orid=orid,
                evid=evid,
                phase=r.get('phase', '-') or '-',
                delta=_g(r, 'delta', -1.0),
                magtype=r.get('magtype', '-') or '-',
                magnitude=_g(r, 'magnitude', -999.0),
                uncertainty=_g(r, 'uncertainty', -999.0),
                magres=_g(r, 'magres', -999.0),
                magdef=r.get('magdef', '-') or '-',
                mmodel=r.get('mmodel', '-') or '-',
                auth=(r.get('auth') or 'imported')[:15], commid=-1,
                lddate=_now_lddate()))
            s.flush()
            n += 1
        if T.get('stamag'):
            cnt['stamag'] = n
        rep.pop('_new_evids', None)

    def fill_chanids(self) -> dict:
        """Point every wfdisc / arrival / sensor row at its sitechan row
        (chanid).  A link that is still valid (row exists, same channel,
        epoch covers the row's time) is kept; a missing or stale one is
        re-resolved with the one rule (_resolve_chanid) — -1 when there is
        no sitechan row or several.  Only changed rows are written.
        Run on Save, after a metadata import and after a sitechan edit."""
        n = {'wfdisc': 0, 'arrival': 0, 'sensor': 0}
        with Session(self._engine) as s:
            idx = _sitechan_index(s)
            var = _loc_variants(s)
            for key, model in (('wfdisc', kb.Wfdisc), ('arrival', kb.Arrival),
                               ('sensor', kb.Sensor)):
                for row in s.query(model).all():
                    # sensor rows are epochs: link on overlap
                    t = ((row.time, row.endtime) if key == 'sensor'
                         else row.time)
                    cur = row.chanid if row.chanid is not None else -1
                    if _chanid_still_valid(idx, cur, row.sta, row.chan, t,
                                           var):
                        continue
                    new, _st = _resolve_chanid(idx, row.sta, row.chan, t,
                                               variants=var)
                    if new != cur:
                        row.chanid = new
                        n[key] += 1
            if any(n.values()):
                s.commit()
                if _DEBUG:
                    print(f"  [DB] fill_chanids: {n}")
        return n

    def deduplicate_wfdisc(self):
        """
        Remove duplicate wfdisc rows that share the same (sta, chan, time).
        Keeps the row with the lowest wfid and deletes the rest.
        Safe to call any time; no-op if the table has no duplicates.
        """
        with Session(self._engine) as s:
            all_rows = s.query(kb.Wfdisc).order_by(kb.Wfdisc.wfid).all()
            seen: dict = {}   # (sta, chan, time) → canonical wfid
            to_delete = []
            for row in all_rows:
                key = (row.sta, row.chan, row.time)
                if key in seen:
                    to_delete.append(row)
                else:
                    seen[key] = row.wfid
            for row in to_delete:
                s.delete(row)
            if to_delete:
                s.commit()
            return len(to_delete)

    def update_wfdisc(self, wfid: int, fields: dict):
        """Update non-key fields of a wfdisc row by wfid."""
        with Session(self._engine) as s:
            row = s.query(kb.Wfdisc).filter_by(wfid=wfid).first()
            if row is None:
                raise ValueError(f"wfdisc wfid={wfid} not found")
            if _DEBUG: print(f"  [DB] wfdisc UPDATE wfid={wfid} fields={list(fields)}")
            for k, v in fields.items():
                if hasattr(row, k):
                    setattr(row, k, v)
            s.commit()

    def delete_wfdisc(self, wfid: int):
        """Delete a wfdisc row by wfid."""
        if _DEBUG: print(f"  [DB] wfdisc DELETE wfid={wfid}")
        with Session(self._engine) as s:
            row = s.query(kb.Wfdisc).filter_by(wfid=wfid).first()
            if row is not None:
                s.delete(row)
                s.commit()

    @staticmethod
    def _data_chans(s, sta: str, chan: str) -> list:
        """Every wfdisc/arrival/detection chan of *sta* that belongs to the
        metadata channel *chan*: *chan* itself plus loc-packed variants
        (BHZ00, BHZ_10 → BHZ) — unless the packed form has its own sitechan
        row, in which case it is a separate channel and is left alone."""
        from ..datasources.wfdisc_source import split_chan_loc
        own = {c for (c,) in s.query(kb.Sitechan.chan).filter_by(sta=sta)}
        found = set()
        for tbl in (kb.Wfdisc, kb.Arrival, kb.Detection):
            found.update(c for (c,) in s.query(tbl.chan)
                         .filter_by(sta=sta).distinct() if c)
        out = {chan}
        for c in found:
            if c != chan and c not in own and split_chan_loc(c)[0] == chan:
                out.add(c)
        return sorted(out)

    @staticmethod
    def _owned(s, model, sta: str, names, ids):
        """SQL condition: rows of *model* at *sta* that belong to the
        sitechan rows *ids* — by chanid when the row is linked; by name
        (*names*, packed variants included) only when it has no valid link
        (chanid -1 or pointing at a sitechan row that no longer exists).
        A row linked to a DIFFERENT sitechan row is never taken, whatever
        its name."""
        valid = [c for (c,) in s.query(kb.Sitechan.chanid).filter_by(sta=sta)]
        unlinked = sa.or_(model.chanid.is_(None), model.chanid <= 0,
                          ~model.chanid.in_(valid))
        return sa.and_(model.sta == sta,
                       sa.or_(model.chanid.in_(list(ids)),
                              sa.and_(unlinked, model.chan.in_(list(names)))))

    def cascade_delete_sta_chan(self, sta: str, chan: str):
        """Delete all rows referencing (sta, chan) from wfdisc, sitechan, sensor,
        and arrival.  Site and instrument are left alone — call
        delete_orphaned_instruments() afterwards to clean up orphaned instrument
        rows."""
        if _DEBUG: print(f"  [DB] cascade DELETE {sta}.{chan}")
        with Session(self._engine) as s:
            dch = self._data_chans(s, sta, chan)
            ids = [c for (c,) in s.query(kb.Sitechan.chanid)
                   .filter_by(sta=sta, chan=chan)]
            arids = [a for (a,) in s.query(kb.Arrival.arid).filter(
                self._owned(s, kb.Arrival, sta, dch, ids))]
            s.query(kb.Wfdisc).filter(
                self._owned(s, kb.Wfdisc, sta, dch, ids)
            ).delete(synchronize_session=False)
            s.query(kb.Sensor).filter(
                self._owned(s, kb.Sensor, sta, [chan], ids)
            ).delete(synchronize_session=False)
            s.query(kb.Sitechan).filter_by(sta=sta, chan=chan).delete()
            s.query(kb.Detection).filter(
                kb.Detection.sta == sta, kb.Detection.chan.in_(dch)
            ).delete(synchronize_session=False)
            s.commit()
        # Arrivals go through delete_pick so their amplitude / stamag /
        # assoc / detection rows don't become orphans
        for arid in arids:
            self.delete_pick(arid)

    def delete_orphaned_instruments(self):
        """Delete instrument rows that are no longer referenced by any sensor row."""
        with Session(self._engine) as s:
            referenced = {r.inid for r in s.query(kb.Sensor.inid).distinct().all()
                          if r.inid is not None}
            orphans = s.query(kb.Instrument).all()
            removed = 0
            for inst in orphans:
                if inst.inid not in referenced:
                    if _DEBUG: print(f"  [DB] instrument DELETE orphan inid={inst.inid}")
                    s.delete(inst)
                    removed += 1
            if removed:
                s.commit()
        return removed

    def cascade_delete_channel_epoch(self, sta: str, chan: str,
                                     t0: float, t1: float, *,
                                     delete_sitechan_rows='auto',
                                     delete_data: bool = False,
                                     loaded_epochs: list = None,
                                     inid: int = None) -> dict:
        """
        Epoch-scoped cascade delete for one (sta, chan) channel epoch
        [t0, t1] (epoch seconds; open-ended epochs use the CSS null times).
        Rows belonging to other epochs of the same channel are NEVER touched.

        Always deletes sensor rows for (sta, chan) overlapping [t0, t1].

        delete_data=True also deletes wfdisc rows overlapping the epoch and
        arrivals (with their amplitude/assoc rows) inside it.

        delete_sitechan_rows:
          True   — the sitechan row(s) for this epoch are an explicit
                   target: always deleted.
          'auto' — guarded sweep: a sitechan epoch row is deleted only when
                   nothing else references the channel in that epoch (no
                   remaining sensor rows, no wfdisc rows, no arrivals, no
                   loaded trace).

        The site row is swept only when the station has nothing left at
        all: no sitechan rows, no wfdisc, no arrivals, no loaded traces.
        Orphaned instrument rows are swept last.

        loaded_epochs: [(sta, chan, starttime_epoch), ...] for loaded traces.
        inid: when given, only sensor rows with that inid are deleted
              (instrument-triggered cascade must not take out a same-channel
              sensor row belonging to a different instrument).
        Returns a counts dict per table.
        """
        loaded = list(loaded_epochs or [])
        t0 = _CSS_T_NULL_LO if t0 is None else float(t0)
        t1 = _CSS_T_NULL_HI if t1 is None else float(t1)
        counts = {'sensor': 0, 'wfdisc': 0, 'arrival': 0,
                  'sitechan': 0, 'site': 0, 'instrument': 0}
        if _DEBUG:
            print(f"  [DB] cascade epoch DELETE {sta}.{chan} "
                  f"[{t0:.0f},{t1:.0f}] data={delete_data} "
                  f"sitechan={delete_sitechan_rows}")

        # wfdisc/arrival rows may carry the loc packed into chan (BHZ00);
        # rows are matched to this channel by chanid first (_owned)
        jd0 = _jdate(max(t0, 0.0))
        jd1 = _jdate(min(t1, _CSS_T_NULL_HI - 1))
        with Session(self._engine) as s:
            dch = self._data_chans(s, sta, chan)
            ids = [c for (c,) in s.query(kb.Sitechan.chanid).filter(
                kb.Sitechan.sta == sta, kb.Sitechan.chan == chan,
                kb.Sitechan.ondate <= jd1,
                sa.or_(kb.Sitechan.offdate == -1,
                       kb.Sitechan.offdate >= jd0))]

        def _loaded_in(w0, w1, chan_=chan):
            return any(ls == sta and (chan_ is None or lc in dch)
                       and w0 <= lt <= w1 for (ls, lc, lt) in loaded)

        # ── sensor + wfdisc (epoch overlap) ────────────────────────────────
        with Session(self._engine) as s:
            _sq = s.query(kb.Sensor).filter(
                self._owned(s, kb.Sensor, sta, [chan], ids),
                kb.Sensor.time <= t1, kb.Sensor.endtime >= t0)
            if inid is not None:
                _sq = _sq.filter(kb.Sensor.inid == int(inid))
            counts['sensor'] = _sq.delete(synchronize_session=False)
            if delete_data:
                counts['wfdisc'] = s.query(kb.Wfdisc).filter(
                    self._owned(s, kb.Wfdisc, sta, dch, ids),
                    kb.Wfdisc.time <= t1, kb.Wfdisc.endtime >= t0,
                ).delete(synchronize_session=False)
            s.commit()

        # ── arrivals in the epoch (amplitude/assoc cascade via delete_pick) ─
        if delete_data:
            with Session(self._engine) as s:
                arids = [int(r[0]) for r in s.query(kb.Arrival.arid).filter(
                    self._owned(s, kb.Arrival, sta, dch, ids),
                    kb.Arrival.time >= t0, kb.Arrival.time <= t1).all()]
            for arid in arids:
                self.delete_pick(arid)
            counts['arrival'] = len(arids)

        # ── sitechan (explicit or guarded) ─────────────────────────────────
        with Session(self._engine) as s:
            cands = s.query(kb.Sitechan).filter(
                kb.Sitechan.sta == sta, kb.Sitechan.chan == chan,
                kb.Sitechan.ondate <= jd1,
                sa.or_(kb.Sitechan.offdate == -1,
                       kb.Sitechan.offdate >= jd0)).all()
            for sc in cands:
                if delete_sitechan_rows is not True:
                    # Guarded: keep the row while anything in its epoch
                    # still references the channel.
                    e0 = (_jdate_to_epoch(sc.ondate)
                          if sc.ondate and sc.ondate > 0 else _CSS_T_NULL_LO)
                    # End of the offdate day, minus a hair — offdate+86400
                    # is exactly the NEXT epoch's ondate midnight, and an
                    # inclusive overlap test there would let the next
                    # epoch's rows pin this one alive.
                    e1 = (_jdate_to_epoch(sc.offdate) + 86399.999
                          if sc.offdate and sc.offdate > 0 else _CSS_T_NULL_HI)
                    _ids = [sc.chanid]
                    in_use = (
                        s.query(kb.Sensor).filter(
                            self._owned(s, kb.Sensor, sta, [chan], _ids),
                            kb.Sensor.time <= e1,
                            kb.Sensor.endtime >= e0).first() is not None
                        or s.query(kb.Wfdisc).filter(
                            self._owned(s, kb.Wfdisc, sta, dch, _ids),
                            kb.Wfdisc.time <= e1,
                            kb.Wfdisc.endtime >= e0).first() is not None
                        or s.query(kb.Arrival).filter(
                            self._owned(s, kb.Arrival, sta, dch, _ids),
                            kb.Arrival.time >= e0,
                            kb.Arrival.time <= e1).first() is not None
                        or _loaded_in(e0, e1)
                    )
                    if in_use:
                        if _DEBUG:
                            print(f"  [DB] cascade epoch: sitechan "
                                  f"{sta}.{chan} ondate={sc.ondate} kept "
                                  f"(still referenced)")
                        continue
                s.delete(sc)
                counts['sitechan'] += 1
            s.commit()

        # ── site (guarded, station-wide) ───────────────────────────────────
        with Session(self._engine) as s:
            sta_used = (
                s.query(kb.Sitechan).filter_by(sta=sta).first() is not None
                or s.query(kb.Wfdisc).filter_by(sta=sta).first() is not None
                or s.query(kb.Arrival).filter_by(sta=sta).first() is not None
                or any(ls == sta for (ls, _lc, _lt) in loaded)
            )
            if not sta_used:
                counts['site'] = s.query(kb.Site).filter_by(
                    sta=sta).delete(synchronize_session=False)
                s.commit()

        # ── orphaned instruments ───────────────────────────────────────────
        counts['instrument'] = self.delete_orphaned_instruments()
        if _DEBUG:
            print(f"  [DB] cascade epoch {sta}.{chan}: {counts}")
        return counts

    def get_sensor_rows_by_inid(self, inid: int) -> list[dict]:
        """Return full sensor rows referencing *inid* (for epoch cascades)."""
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in
                    s.query(kb.Sensor).filter_by(inid=int(inid)).all()]

    def clear_wfdisc_rows(self):
        """Delete ALL wfdisc rows (used when a fresh load replaces previous data)."""
        if _DEBUG: print("  [DB] wfdisc DELETE ALL")
        with Session(self._engine) as s:
            s.query(kb.Wfdisc).delete()
            s.commit()

    # ── Arrivals (picks) ──────────────────────────────────────────────────────

    def add_pick(self, sta: str, chan: str, time_epoch: float,
                 phase: str, uncertainty: float = -1.0,
                 azimuth: float = -1.0, delaz: float = -1.0,
                 slow: float = -1.0,    delslo: float = -1.0,
                 amp: float = -1.0,     per: float = -1.0,
                 snr: float = -1.0,     auth: str = 'GWV',
                 filt: str = None,      state: str = '-',
                 loc: str = None) -> int:
        """Insert a CSS arrival row. Returns arid.
        *loc*: location of the picked trace — links chanid to the right
        co-located sitechan row even when the arrival chan is plain.

        If *filt* is given, a companion detection row is written recording
        processing provenance: srcid=auth, tagname='arid', state (detector
        state code, e.g. 'l' analyst / 'd' detector), filter description."""
        with Session(self._engine) as s:
            arid = _next_id(s, 'arrival', 'arid')
            # chanid: the sitechan row this pick's channel/epoch belongs to
            _cid, _ = _resolve_chanid(_sitechan_index(s, [sta]), sta, chan,
                                      time_epoch, loc,
                                      _loc_variants(s, [sta]))
            row  = kb.Arrival(
                sta      = sta,
                time     = time_epoch,
                arid     = arid,
                jdate    = _jdate(time_epoch),
                stassid  = -1,
                chanid   = _cid,
                chan     = chan,
                iphase   = phase,
                stype    = '-',
                deltim   = uncertainty if uncertainty is not None else -1.0,
                azimuth  = azimuth,
                delaz    = delaz,
                slow     = slow,
                delslo   = delslo,
                ema      = -1.0,
                rect     = -1.0,
                amp      = amp,
                per      = per,
                logat    = -999.0,
                clip     = 'n',
                fm       = '-',
                snr      = snr,
                qual     = '-',
                auth     = auth,
                commid   = -1,
                lddate   = _now_lddate(),
            )
            s.add(row)
            if filt is not None:
                s.add(kb.Detection(
                    srcid   = auth,
                    tagname = 'arid',
                    sta     = sta,
                    chan    = chan,
                    time    = time_epoch,
                    arid    = arid,
                    state   = state,
                    filter  = str(filt)[:30],
                    snr     = snr,
                    lddate  = _now_lddate(),
                ))
            s.commit()
            if _DEBUG:
                print(f"  [DB] arrival INSERT arid={arid} sta={sta} phase={phase} time={time_epoch:.3f}"
                      + (f" filt='{filt}'" if filt is not None else ""))
            return arid

    def update_detection(self, arid: int, **fields):
        """Update a detection row by arid (time/filter/snr on re-pick)."""
        with Session(self._engine) as s:
            row = s.query(kb.Detection).filter_by(arid=int(arid)).first()
            if row:
                for k, v in fields.items():
                    setattr(row, k, v)
                row.lddate = _now_lddate()
                s.commit()
                if _DEBUG: print(f"  [DB] detection UPDATE arid={arid} "
                                 f"fields={list(fields)}")

    def get_all_detections(self) -> list[dict]:
        """Return all detection rows as dicts (metadata viewer)."""
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in
                    s.query(kb.Detection).order_by(kb.Detection.time)]
            if _DEBUG: print(f"  [DB] detection READ {len(rows)} row(s)")
            return rows

    def get_detection_map(self) -> dict:
        """Return {arid: detection row dict} for all detection rows."""
        with Session(self._engine) as s:
            rows = s.query(kb.Detection).all()
            out = {}
            for r in rows:
                out[int(r.arid)] = _row_to_dict(r)
            if _DEBUG: print(f"  [DB] detection READ {len(out)} row(s)")
            return out

    def update_pick(self, arid: int, **kwargs):
        with Session(self._engine) as s:
            row = s.query(kb.Arrival).filter_by(arid=arid).first()
            if row:
                if _DEBUG: print(f"  [DB] arrival UPDATE arid={arid} fields={list(kwargs)}")
                for k, v in kwargs.items():
                    setattr(row, k, v)
                s.commit()

    def update_arrival_time(self, arid: int, new_time: float):
        """Move an arrival to a new time. Updates time, jdate, lddate."""
        with Session(self._engine) as s:
            row = s.query(kb.Arrival).filter_by(arid=arid).first()
            if row:
                row.time   = round(new_time, 3)
                row.jdate  = _jdate(new_time)
                row.lddate = _now_lddate()
                det = s.query(kb.Detection).filter_by(arid=arid).first()
                if det:
                    det.time   = round(new_time, 3)
                    det.lddate = _now_lddate()
                s.commit()
                print(f"  [DB] arrival UPDATE arid={arid} "
                      f"time={round(new_time, 3)}")

    def update_arrival(self, arid: int, fields: dict):
        """Update arbitrary fields on an arrival row by arid."""
        self.update_pick(arid, **fields)

    def get_all_arrivals(self) -> list[dict]:
        """Return all arrival rows as dicts (alias for get_all_picks)."""
        return self.get_all_picks()

    def delete_arrival(self, arid: int):
        """Delete arrival row by arid (alias for delete_pick)."""
        self.delete_pick(arid)

    def delete_pick(self, arid: int) -> dict:
        """Delete an arrival and its amplitude / stamag / assoc / detection rows.
        Returns a snapshot of every deleted row so restore_pick() can put
        the pick back exactly (Ctrl+Z after a delete)."""
        if _DEBUG: print(f"  [DB] arrival DELETE arid={arid}")
        with Session(self._engine) as s:
            snap = {
                'arrival':   [_row_to_dict(r) for r in
                              s.query(kb.Arrival).filter_by(arid=arid)],
                'assoc':     [_row_to_dict(r) for r in
                              s.query(kb.Assoc).filter_by(arid=arid)],
                'amplitude': [_row_to_dict(r) for r in
                              s.query(kb.Amplitude).filter_by(arid=arid)],
                'detection': [_row_to_dict(r) for r in
                              s.query(kb.Detection).filter_by(arid=arid)],
                'stamag':    [_row_to_dict(r) for r in
                              s.query(kb.Stamag).filter_by(arid=arid)],
            }
            # Station magnitudes computed from this pick go with it (a stamag
            # pointing at a missing arrival is an orphan)
            s.query(kb.Stamag).filter_by(arid=arid).delete()
            n_amp = s.query(kb.Amplitude).filter_by(arid=arid).delete()
            if n_amp and _DEBUG:
                print(f"  [DB] amplitude DELETE {n_amp} row(s) for arid={arid}")
            n_asc = s.query(kb.Assoc).filter_by(arid=arid).delete()
            if n_asc and _DEBUG:
                print(f"  [DB] assoc DELETE {n_asc} row(s) for arid={arid}")
            s.query(kb.Detection).filter_by(arid=arid).delete()
            s.query(kb.Arrival).filter_by(arid=arid).delete()
            s.commit()
        return snap

    def restore_pick(self, snap: dict) -> int | None:
        """Re-insert a delete_pick() snapshot — the arrival with its assoc,
        amplitude, stamag and detection rows (assocs/stamags of origins
        deleted in the meantime are skipped).  Keeps the original arid (and ampids)
        unless a new row has taken it since (IDs are MAX+1), in which case
        fresh ids are assigned and the related rows follow.  Returns the
        arid, or None if the snapshot holds no arrival."""
        arr = (snap or {}).get('arrival') or []
        if not arr:
            return None
        cols = lambda tbl: {c.key for c in tbl.__table__.columns}
        with Session(self._engine) as s:
            old = int(arr[0]['arid'])
            arid = old
            if s.query(kb.Arrival).filter_by(arid=old).first() is not None:
                arid = _next_id(s, 'arrival', 'arid')
            c_arr = cols(kb.Arrival)
            for r in arr:
                d = {k: v for k, v in r.items() if k in c_arr}
                d['arid'] = arid
                s.add(kb.Arrival(**d))
            live_orids = {o for (o,) in s.query(kb.Origin.orid)}
            for tbl, key in ((kb.Assoc, 'assoc'), (kb.Detection, 'detection')):
                c = cols(tbl)
                for r in snap.get(key) or []:
                    if key == 'assoc' and r.get('orid') not in live_orids:
                        continue          # origin deleted since (e.g. Clear Event)
                    d = {k: v for k, v in r.items() if k in c}
                    d['arid'] = arid
                    s.add(tbl(**d))
            c_amp = cols(kb.Amplitude)
            ampid_map = {}
            for r in snap.get('amplitude') or []:
                d = {k: v for k, v in r.items() if k in c_amp}
                d['arid'] = arid
                if s.query(kb.Amplitude).filter_by(ampid=d.get('ampid')).first():
                    new_ampid = _next_id(s, 'amplitude', 'ampid')
                    ampid_map[d.get('ampid')] = new_ampid
                    d['ampid'] = new_ampid
                s.add(kb.Amplitude(**d))
            c_sm = cols(kb.Stamag)
            live_magids = {m for (m,) in s.query(kb.Netmag.magid)}
            for r in snap.get('stamag') or []:
                if r.get('magid') not in live_magids:
                    continue              # network magnitude removed since
                if r.get('orid') is not None and r.get('orid') not in live_orids:
                    continue
                d = {k: v for k, v in r.items() if k in c_sm}
                d['arid'] = arid
                d['ampid'] = ampid_map.get(d.get('ampid'), d.get('ampid'))
                s.add(kb.Stamag(**d))
            s.commit()
        if _DEBUG:
            print(f"  [DB] arrival RESTORE arid={arid}"
                  + (f" (was {old})" if arid != old else ""))
        return arid

    def purge_orphan_detections(self) -> int:
        """Delete detection rows whose arid no longer exists in arrival.
        Detection is a 1:1 provenance companion of an arrival — a detection
        without its arrival is always garbage (e.g. left behind by delete
        paths that predate detection cleanup).  Idempotent; run on open.
        Returns the number of rows purged."""
        try:
            with Session(self._engine) as s:
                n = (s.query(kb.Detection)
                      .filter(~kb.Detection.arid.in_(
                          s.query(kb.Arrival.arid)))
                      .delete(synchronize_session=False))
                s.commit()
            if n:
                print(f"  [DB] detection PURGE {n} orphan row(s) "
                      f"(no matching arrival)")
            return n
        except Exception as e:
            _dbg(1, f"analysis.db.purge_orphan_detections swallowed: {e}")
            return 0

    def delete_detection(self, sta: str, chan: str, time: float, arid: int):
        """Delete a single detection provenance row by its full primary key."""
        if _DEBUG: print(f"  [DB] detection DELETE {sta}.{chan} "
                         f"t={time} arid={arid}")
        with Session(self._engine) as s:
            s.query(kb.Detection).filter_by(
                sta=sta, chan=chan, time=time, arid=arid).delete()
            s.commit()

    def delete_picks_by_auth(self, auths) -> int:
        """Bulk-delete arrivals (plus their amplitude, stamag, assoc and
        detection rows) whose auth is in *auths*.  Returns number of
        arrivals deleted."""
        auths = [a for a in auths if a]
        if not auths:
            return 0
        with Session(self._engine) as s:
            arids = [a[0] for a in
                     s.query(kb.Arrival.arid)
                      .filter(kb.Arrival.auth.in_(auths))]
            if not arids:
                return 0
            for i in range(0, len(arids), 500):
                chunk = arids[i:i + 500]
                s.query(kb.Amplitude).filter(
                    kb.Amplitude.arid.in_(chunk)).delete(
                    synchronize_session=False)
                s.query(kb.Stamag).filter(
                    kb.Stamag.arid.in_(chunk)).delete(
                    synchronize_session=False)
                s.query(kb.Assoc).filter(
                    kb.Assoc.arid.in_(chunk)).delete(
                    synchronize_session=False)
                s.query(kb.Detection).filter(
                    kb.Detection.arid.in_(chunk)).delete(
                    synchronize_session=False)
                s.query(kb.Arrival).filter(
                    kb.Arrival.arid.in_(chunk)).delete(
                    synchronize_session=False)
            s.commit()
            print(f"  [DB] arrival DELETE {len(arids)} row(s) "
                  f"by auth {auths}")
            return len(arids)

    def get_picks(self, sta: str = None, t0: float = None,
                  t1: float = None, phase: str = None) -> list[dict]:
        """Query arrival table with optional filters."""
        with Session(self._engine) as s:
            q = s.query(kb.Arrival)
            if sta:
                q = q.filter_by(sta=sta)
            if phase:
                q = q.filter_by(iphase=phase)
            if t0 is not None:
                q = q.filter(kb.Arrival.time >= t0)
            if t1 is not None:
                q = q.filter(kb.Arrival.time <= t1)
            rows = [_row_to_dict(r) for r in q.order_by(kb.Arrival.time)]
            if _DEBUG: print(f"  [DB] arrival READ {len(rows)} row(s)")
            return rows

    def get_all_picks(self) -> list[dict]:
        return self.get_picks()

    def import_arrivals(self, rows: list) -> int:
        """Insert arrival rows with NEW arids (Metadata dialog "add row").
        Any arid in *rows* is ignored — file imports go through
        import_css_tables, which remaps arids.  An identical arrival
        (sta + chan + time + iphase) is not duplicated.  Returns count."""
        rows = [{**r, 'arid': None} for r in rows]
        return self.import_css_tables({'arrival': rows},
                                      fill=False)['counts'].get('arrival', 0)

    # ── Origins ───────────────────────────────────────────────────────────────

    def add_origin(self, lat: float, lon: float, depth: float,
               time_epoch: float, auth: str = 'GWV',
               etype: str = '-', algorithm: str = '-',
               nass: int = 0, ndef: int = 0) -> int:
        """Insert a CSS origin row. Returns orid."""
        with Session(self._engine) as s:
            orid = _next_id(s, 'origin', 'orid')
            evid = _next_id(s, 'event',  'evid')
            lat        = round(lat,        4)
            lon        = round(lon,        4)
            depth      = round(depth,      2)
            time_epoch = round(time_epoch, 3)
            row  = kb.Origin(
                lat      = lat,
                lon      = lon,
                depth    = depth,
                time     = time_epoch,
                orid     = orid,
                evid     = evid,
                jdate    = _jdate(time_epoch),
                nass     = nass,
                ndef     = ndef,
                ndp      = -1,
                grn      = -1,
                srn      = -1,
                etype    = etype,
                depdp    = -1.0,
                dtype    = '-',
                mb       = -999.0,
                mbid     = -1,
                ms       = -999.0,
                msid     = -1,
                ml       = -999.0,
                mlid     = -1,
                algorithm = algorithm,
                auth     = auth,
                commid   = -1,
                lddate   = _now_lddate(),
            )
            # Also create event row pointing to this origin as preferred
            evt = kb.Event(
                evid   = evid,
                evname = '',
                prefor = orid,
                auth   = auth,
                commid = -1,
                lddate = _now_lddate(),
            )
            s.add(row)
            s.add(evt)
            try:
                s.commit()
                if _DEBUG: print(f"  [DB] origin INSERT orid={orid} lat={lat:.3f} lon={lon:.3f}")
                self.fill_regions()
                return orid
            except IntegrityError:
                s.rollback()
                existing = s.query(kb.Origin).filter_by(
                    lat=lat, lon=lon, depth=depth,
                    time=time_epoch, auth=auth,
                ).first()
                if existing:
                    if _DEBUG: print(f"  [DB] origin DUPLICATE — returning existing orid={existing.orid}")
                    return existing.orid
                raise

    def import_origins(self, rows: list) -> int:
        """Insert origin rows with NEW orid / evid (Metadata dialog "add
        row").  Any orid/evid in *rows* is ignored — file imports go through
        import_css_tables, which remaps them.  An identical origin (time +
        lat + lon + depth + auth) is not duplicated.  Returns count."""
        rows = [{**r, 'orid': None, 'evid': None} for r in rows]
        return self.import_css_tables({'origin': rows},
                                      fill=False)['counts'].get('origin', 0)

    def get_origins(self) -> list:
        """Return all origin rows as dicts."""
        with Session(self._engine) as s:
            rows = [_row_to_dict(r) for r in
                    s.query(kb.Origin).order_by(kb.Origin.time)]
            if _DEBUG: print(f"  [DB] origin READ {len(rows)} row(s)")
            return rows

    def get_preferred_origin(self) -> dict | None:
        """
        Return the preferred origin dict by reading event.prefor,
        or the most recent origin if no event row exists.
        Returns None if no origins in DB.
        """
        with Session(self._engine) as s:
            # Try event table first — get the prefor of the most recent event
            try:
                evt = (s.query(kb.Event)
                         .order_by(kb.Event.lddate.desc())
                         .first())
                if evt is not None:
                    prefor = getattr(evt, "prefor", None)
                    if prefor is not None and prefor > 0:
                        row = s.query(kb.Origin).filter_by(orid=prefor).first()
                        if row:
                            return _row_to_dict(row)
            except Exception as _e:
                print(f"  get_preferred_origin (event table): {_e}")
            # Fallback: most recent origin by lddate
            try:
                row = (s.query(kb.Origin)
                         .order_by(kb.Origin.lddate.desc())
                         .first())
                return _row_to_dict(row) if row else None
            except Exception:
                return None

    def update_event_prefor(self, orid: int):
        """Set event.prefor = *orid* on the origin's event row.

        Bumps the event lddate so get_preferred_origin() (which reads the
        most-recent event) picks this event on project restore.  Creates
        the event row if the origin's evid has none."""
        with Session(self._engine) as s:
            org = s.query(kb.Origin).filter_by(orid=orid).first()
            if org is None:
                raise ValueError(f"orid {orid} not found in origin table")
            evt = s.query(kb.Event).filter_by(evid=org.evid).first()
            if evt is None:
                evt = kb.Event(evid=org.evid, evname='', prefor=orid,
                               auth=org.auth, commid=-1,
                               lddate=_now_lddate())
                s.add(evt)
            else:
                evt.prefor = orid
                evt.lddate = _now_lddate()
            s.commit()
            if _DEBUG:
                print(f"  [DB] event UPDATE evid={evt.evid} prefor={orid}")

    def update_origin(self, orid: int, **kwargs):
        with Session(self._engine) as s:
            row = s.query(kb.Origin).filter_by(orid=orid).first()
            if row:
                if _DEBUG: print(f"  [DB] origin UPDATE orid={orid} fields={list(kwargs)}")
                for k, v in kwargs.items():
                    setattr(row, k, v)
                if ('lat' in kwargs or 'lon' in kwargs) and 'grn' not in kwargs:
                    row.grn = -1          # relocated → Flinn-Engdahl region recomputed
                s.commit()
        if 'lat' in kwargs or 'lon' in kwargs:
            self.fill_regions()

    def fill_regions(self) -> int:
        """Set origin.grn (Flinn-Engdahl geographic region) wherever it is
        missing, and add the region names to the gregion table.  Returns the
        number of origins filled."""
        from .feregion import fe_region
        if getattr(self, 'defer_regions', False):
            return 0             # batch import in progress — filled once at the end
        n = 0
        try:
            with Session(self._engine) as s:
                rows = s.query(kb.Origin).filter(
                    sa.or_(kb.Origin.grn.is_(None), kb.Origin.grn <= 0)).all()
                names = {}
                for row in rows:
                    grn, name = fe_region(row.lat, row.lon)
                    if grn > 0:
                        row.grn = grn
                        names[grn] = name
                        n += 1
                for grn, name in names.items():
                    if s.query(kb.Gregion).filter_by(grn=grn).first() is None:
                        s.add(kb.Gregion(grn=grn, grname=name[:40], lddate=datetime.utcnow()))
                s.commit()
        except Exception as e:
            # Rolled back — nothing was set.  Report once per run, not per origin.
            if not getattr(self, '_regions_error_shown', False):
                self._regions_error_shown = True
                print(f"  [DB] fill_regions failed (shown once): {str(e).splitlines()[0]}")
            return 0
        if n and _DEBUG:
            print(f"  [DB] Flinn-Engdahl region set on {n} origin(s)")
        return n

    def delete_origin(self, orid: int):
        """Delete origin (and its associated event row) by orid."""
        if _DEBUG: print(f"  [DB] origin DELETE orid={orid}")
        with Session(self._engine) as s:
            row = s.query(kb.Origin).filter_by(orid=orid).first()
            if row:
                evid = getattr(row, 'evid', None)
                s.delete(row)
                if evid is not None and evid > 0:
                    evt = s.query(kb.Event).filter_by(evid=evid).first()
                    if evt:
                        s.delete(evt)
            s.commit()

    def get_origin(self, orid: int) -> dict | None:
        with Session(self._engine) as s:
            row = s.query(kb.Origin).filter_by(orid=orid).first()
            return _row_to_dict(row) if row else None

    # ── FK → arrival bridge ───────────────────────────────────────────────────

    def accept_fk_result(self, refsta: str, chan: str, time_epoch: float,
                         azimuth: float, delaz: float,
                         slow: float,    delslo: float,
                         snr: float = -1.0,
                         amp: float = -1.0, per: float = -1.0,
                         deltim: float = -1.0, phase: str = 'I',
                         arid: int = None) -> int:
        """
        Commit an FK result as a CSS arrival row.
        sta is set to REFSTA; auth is 'GWV_FK'.
        phase  — analyst-selected phase code ('P', 'Pn', 'I', …)
        amp    — zero-to-peak amplitude of the beam in the analysis window (counts or Pa)
        per    — dominant period of the beam in the analysis window (seconds)
        deltim — arrival time uncertainty = 1/(2*fmax), the timing resolution of the bandpass
        arid   — existing analyst pick to adopt: that row is updated in place
                 (its time is preserved) instead of inserting a new arrival
        Returns the arid (new, or existing if this re-measures the same arrival).

        Re-accept handling: an existing GWV_FK arrival with the same
        (sta, time, chan, iphase) is looked up first (a code-level check —
        the arrival table's only key is arid).  Re-running FK with the same
        window yields the same midpoint time — treat that as a re-measurement
        and update the existing row in place, keeping its arid (and any
        linked amplitude/assoc rows).
        """
        phase = phase or 'I'
        # Adopt an existing analyst pick: update THAT arrival in place with
        # the FK measurement — keeps the analyst's timing and any linked
        # amplitude/assoc rows, re-stations it to the beam (refsta/chan).
        if arid is not None:
            with Session(self._engine) as s:
                row = s.query(kb.Arrival).filter_by(arid=int(arid)).first()
                if row:
                    if _DEBUG: print(f"  [DB] arrival FK-ADOPT arid={arid} "
                                     f"{row.sta}->{refsta} {phase} "
                                     f"t={row.time:.3f} (pick time kept)")
                    row.sta     = refsta
                    row.chan    = chan[:8]
                    row.iphase  = phase[:8]
                    row.auth    = 'GWV_FK'
                    row.azimuth = azimuth
                    row.delaz   = delaz
                    row.slow    = slow
                    row.delslo  = delslo
                    row.snr     = snr
                    row.amp     = amp
                    row.per     = per
                    row.deltim  = deltim
                    row.lddate  = _now_lddate()
                    s.commit()
                    return int(arid)
                # arid vanished (deleted mid-session) — fall through to insert
        with Session(self._engine) as s:
            existing = s.query(kb.Arrival).filter_by(
                sta=refsta, time=time_epoch, chan=chan,
                iphase=phase, auth='GWV_FK').first()
            if existing:
                if _DEBUG: print(f"  [DB] arrival RE-ACCEPT arid={existing.arid} "
                                 f"{refsta} {phase} t={time_epoch:.3f}")
                existing.azimuth = azimuth
                existing.delaz   = delaz
                existing.slow    = slow
                existing.delslo  = delslo
                existing.snr     = snr
                existing.amp     = amp
                existing.per     = per
                existing.deltim  = deltim
                existing.lddate  = _now_lddate()
                s.commit()
                return int(existing.arid)
        return self.add_pick(
            sta         = refsta,
            chan        = chan,
            time_epoch  = time_epoch,
            phase       = phase,
            azimuth     = azimuth,
            delaz       = delaz,
            slow        = slow,
            delslo      = delslo,
            snr         = snr,
            amp         = amp,
            per         = per,
            uncertainty = deltim,
            auth        = 'GWV_FK',
        )

    # ── Association ───────────────────────────────────────────────────────────

    def associate(self, arid: int, orid: int, phase: str,
                  sta: str = '', delta: float = -1.0,
                  seaz: float = -1.0, esaz: float = -1.0,
                  timeres: float = -999.0, azres: float = -999.0,
                  slores: float = -999.0, wgt: float = -1.0,
                  azdef: str = '-', timedef: str = None):
        """*azdef*: 'd' = this arrival's azimuth defines the location of
        *orid*, 'n' = measured but not used, '-' = never measured/decided
        (treated as not defining — see set_azdef).  *timedef* None = 'd'
        when a time residual is given, else '-'; pass 'n' for an
        association whose TIME must not be used (e.g. an unreviewed
        AutoPick made only for its azimuth — Locate leaves it unchecked)."""
        with Session(self._engine) as s:
            delta   = round(delta,   3)   # degrees, 3dp = ~100m arc
            seaz    = round(seaz,    2)   # degrees azimuth, 2dp = 0.01° sufficient
            esaz    = round(esaz,    2)   # degrees azimuth
            timeres = round(timeres, 3)   # seconds, 3dp = 1ms
            azres   = round(azres,   2)   # degrees
            slores  = round(slores,  4)   # s/km slowness, 4dp meaningful
            row = kb.Assoc(
                arid    = arid,
                orid    = orid,
                sta     = sta,
                phase   = phase,
                belief  = -1.0,
                delta   = delta,
                seaz    = seaz,
                esaz    = esaz,
                timeres = timeres,
                timedef = (timedef if timedef in ('d', 'n', '-') else
                           'd' if timeres != -999.0 else '-'),
                azres   = azres,
                azdef   = azdef if azdef in ('d', 'n') else '-',
                slores  = slores,
                slodef  = '-',
                emares  = -999.0,
                wgt     = wgt,
                vmodel  = '-',
                commid  = -1,
                lddate  = _now_lddate(),
            )
            s.add(row)
            s.commit()

    # ── Azimuth-defining flags (assoc.azdef) — ONE implementation shared by
    #    the Locate dialog and the 3C Polarization Ring so they always agree:
    #    'd' = used by the locator, 'n' = measured but excluded,
    #    '-' = no decision / never measured → excluded.

    def get_azdef_flags(self, orid: int) -> dict:
        """{arid: azdef} for every arrival associated with *orid*."""
        with Session(self._engine) as s:
            return {int(r.arid): (r.azdef or '-') for r in
                    s.query(kb.Assoc.arid, kb.Assoc.azdef).filter_by(orid=orid)}

    def set_azdef(self, arid: int, orid: int, defining: bool,
                  azres: float = None) -> bool:
        """Mark arrival *arid*'s azimuth as defining ('d') or not ('n') for
        origin *orid*.  Creates the association if the arrival is not yet
        associated with *orid* (phase/sta from the arrival; timedef 'n' —
        only the azimuth decision is made here, the time is not used).
        Returns True if written."""
        flag = 'd' if defining else 'n'
        with Session(self._engine) as s:
            a = s.query(kb.Assoc).filter_by(arid=arid, orid=orid).first()
            if a is None:
                arr = s.query(kb.Arrival).filter_by(arid=arid).first()
                if arr is None:
                    return False
                # azimuth-only association: its TIME is not used ('n')
                a = kb.Assoc(arid=arid, orid=orid, sta=arr.sta or '-',
                             phase=arr.iphase or '-', belief=-1.0,
                             delta=-1.0, seaz=-1.0, esaz=-1.0,
                             timeres=-999.0, timedef='n', azres=-999.0,
                             azdef=flag, slores=-999.0, slodef='-',
                             emares=-999.0, wgt=-1.0, vmodel='-', commid=-1,
                             lddate=_now_lddate())
                s.add(a)
            else:
                a.azdef = flag
                a.lddate = _now_lddate()
            if azres is not None:
                a.azres = round(float(azres), 2)
            s.commit()
        if _DEBUG:
            print(f"  [DB] assoc azdef arid={arid} orid={orid} → {flag}")
        return True

    def get_timedef(self, arid: int, orid: int):
        """assoc.timedef of *arid* for *orid* ('d' / 'n' / …), or None when
        the arrival is not associated with that origin."""
        with Session(self._engine) as s:
            a = s.query(kb.Assoc.timedef).filter_by(arid=arid, orid=orid).first()
            return None if a is None else (a.timedef or '-')

    def set_timedef(self, arid: int, orid: int, defining: bool) -> bool:
        """Mark arrival *arid*'s TIME as defining ('d') or not ('n') for an
        EXISTING association with *orid* — Locate opens with non-defining
        times unchecked.  Returns True if written (False: not associated)."""
        flag = 'd' if defining else 'n'
        with Session(self._engine) as s:
            a = s.query(kb.Assoc).filter_by(arid=arid, orid=orid).first()
            if a is None:
                return False
            a.timedef = flag
            a.lddate = _now_lddate()
            s.commit()
        if _DEBUG:
            print(f"  [DB] assoc timedef arid={arid} orid={orid} → {flag}")
        return True

    def get_arrival(self, arid: int) -> dict | None:
        with Session(self._engine) as s:
            r = s.query(kb.Arrival).filter_by(arid=int(arid)).first()
            return _row_to_dict(r) if r is not None else None

    # first version of the 3C ring wrote its whole remark untagged with this
    # text; such a remark is the ring's alone and is replaced, not kept
    _LEGACY_RING_REMARK = "3C polarization ring"

    def set_arrival_remark(self, arid: int, text: str,
                           tag: str = None) -> int:
        """Attach *text* to arrival *arid* as a CSS remark (arrival.commid →
        remark rows, 80 characters each).

        tag given (e.g. "3C:"): *text* is ONE tagged line (prefixed with
        *tag* if it isn't, cut to 80 characters).  Lines of the arrival's
        remark that start with *tag* are replaced by it; every other line —
        an analyst's note on the pick — is kept, in order, and the lines are
        renumbered.  The arrival keeps its commid.

        tag=None: the whole remark is replaced by *text* (split into
        80-character lines).  Returns the commid (-1: no such arrival)."""
        text = str(text or '')
        with Session(self._engine) as s:
            arr = s.query(kb.Arrival).filter_by(arid=int(arid)).first()
            if arr is None:
                return -1
            commid = int(arr.commid) if (arr.commid or -1) > 0 else None
            old = []
            if commid is not None:
                # text column only — no Remark objects in the session, so
                # deleting and re-adding the same (commid, lineno) keys
                # below can never collide with a loaded instance
                old = [txt or '' for (txt,) in
                       s.query(kb.Remark.remark).filter_by(commid=commid)
                       .order_by(kb.Remark.lineno).all()]
            if tag:
                line = (text if text.startswith(tag) else f"{tag} {text}")[:80]
                if "".join(old).startswith(self._LEGACY_RING_REMARK):
                    keep = []                 # old untagged ring remark
                else:
                    keep = [ln for ln in old if not ln.startswith(tag)]
                lines = keep + [line]
            else:
                lines = [text[i:i + 80] for i in range(0, len(text), 80)] or ['']
            if commid is not None:
                s.query(kb.Remark).filter_by(commid=commid).delete(
                    synchronize_session=False)
                s.flush()
            else:
                commid = _next_id(s, 'remark', 'commid')
            for k, ln in enumerate(lines, start=1):
                s.add(kb.Remark(commid=commid, lineno=k, remark=ln,
                                lddate=_now_lddate()))
            arr.commid = commid
            s.commit()
        return commid

    def get_remark(self, commid) -> str:
        """The whole remark *commid* (its lines joined), '' if none."""
        if commid is None or int(commid) <= 0:
            return ""
        with Session(self._engine) as s:
            rows = (s.query(kb.Remark).filter_by(commid=int(commid))
                    .order_by(kb.Remark.lineno).all())
            return "".join(r.remark or '' for r in rows)

    def get_remark_line(self, commid, tag: str) -> str:
        """The first line of remark *commid* that starts with *tag*, else ''."""
        if commid is None or int(commid) <= 0 or not tag:
            return ""
        with Session(self._engine) as s:
            for r in (s.query(kb.Remark).filter_by(commid=int(commid))
                      .order_by(kb.Remark.lineno).all()):
                if (r.remark or '').startswith(tag):
                    return r.remark
        return ""

    def purge_orphan_remarks(self) -> int:
        """Delete remark rows whose commid no table references any more
        (left behind by pick deletes).  Run on open, so Ctrl+Z inside a
        session still restores a deleted pick with its remark.  Returns
        the number of rows purged."""
        try:
            with Session(self._engine) as s:
                used = set()
                for name in dir(kb):
                    tbl = getattr(kb, name)
                    t = getattr(tbl, '__table__', None)
                    if t is None or tbl is kb.Remark or 'commid' not in t.c:
                        continue
                    try:
                        used |= {int(c) for (c,) in
                                 s.query(getattr(tbl, 'commid')).distinct()
                                 if c is not None and int(c) > 0}
                    except Exception:
                        s.rollback()          # table absent in this file
                all_ids = {int(c) for (c,) in
                           s.query(kb.Remark.commid).distinct()
                           if c is not None}
                dead = sorted(all_ids - used)
                n = 0
                for i in range(0, len(dead), 500):
                    n += (s.query(kb.Remark)
                          .filter(kb.Remark.commid.in_(dead[i:i + 500]))
                          .delete(synchronize_session=False))
                s.commit()
            if n:
                print(f"  [DB] remark PURGE {n} orphan row(s)")
            return n
        except Exception as e:
            _dbg(1, f"analysis.db.purge_orphan_remarks swallowed: {e}")
            return 0

    def get_associated_picks(self, orid: int) -> list[dict]:
        with Session(self._engine) as s:
            rows = s.query(kb.Assoc).filter_by(orid=orid).all()
            return [_row_to_dict(r) for r in rows]

    def get_assoc_orids(self, arid: int) -> set:
        """Origins an arrival is associated with."""
        with Session(self._engine) as s:
            return {int(r.orid) for r in
                    s.query(kb.Assoc.orid).filter_by(arid=arid)}

    def unassociate(self, arid: int, orid: int) -> int:
        """Remove the assoc row linking *arid* to *orid*; returns rows deleted."""
        with Session(self._engine) as s:
            n = s.query(kb.Assoc).filter_by(arid=arid, orid=orid).delete()
            s.commit()
        if _DEBUG: print(f"  [DB] assoc DELETE arid={arid} orid={orid} ({n})")
        return n

    def delete_origerr(self, orid: int) -> int:
        with Session(self._engine) as s:
            n = s.query(kb.Origerr).filter_by(orid=orid).delete()
            s.commit()
        return n

    def prune_origin_arrivals(self, orid: int, drop_arids) -> int:
        """Unassociate *drop_arids* from *orid*; arrivals no other origin
        still references are deleted with their amplitude / stamag / assoc /
        detection rows.  origin.nass/ndef are set to the remaining count.
        Returns the number of assocs kept."""
        drop = sorted({int(a) for a in drop_arids})
        _CH = 500
        with Session(self._engine) as s:
            n_all = s.query(kb.Assoc).filter_by(orid=orid).count()
            for i in range(0, len(drop), _CH):
                chunk = drop[i:i + _CH]
                s.query(kb.Assoc).filter(
                    kb.Assoc.orid == orid, kb.Assoc.arid.in_(chunk)).delete(
                        synchronize_session=False)
            s.commit()
            still_used = set()
            for i in range(0, len(drop), _CH):
                chunk = drop[i:i + _CH]
                still_used |= {int(r[0]) for r in s.query(kb.Assoc.arid).filter(
                    kb.Assoc.arid.in_(chunk)).all()}
            orphans = [a for a in drop if a not in still_used]
            for i in range(0, len(orphans), _CH):
                chunk = orphans[i:i + _CH]
                for tbl in (kb.Amplitude, kb.Stamag, kb.Assoc, kb.Detection,
                            kb.Arrival):
                    s.query(tbl).filter(tbl.arid.in_(chunk)).delete(
                        synchronize_session=False)
            n_kept = max(0, n_all - len(drop))
            s.query(kb.Origin).filter_by(orid=orid).update(
                {'nass': n_kept, 'ndef': n_kept})
            s.commit()
        return n_kept

    def get_sensor_at(self, sta: str, chan: str, epoch: float,
                      any_epoch_fallback: bool = True) -> dict | None:
        """Sensor row for sta/chan covering *epoch* (else, optionally, any)."""
        with Session(self._engine) as s:
            row = (s.query(kb.Sensor).filter_by(sta=sta, chan=chan)
                   .filter(kb.Sensor.time <= epoch, kb.Sensor.endtime >= epoch)
                   .first())
            if row is None and any_epoch_fallback:
                row = s.query(kb.Sensor).filter_by(sta=sta, chan=chan).first()
            return _row_to_dict(row) if row else None

    def find_sensor(self, sta: str, chan: str, time_epoch: float) -> dict | None:
        """Sensor row with exactly this (sta, chan, time) key."""
        with Session(self._engine) as s:
            row = s.query(kb.Sensor).filter_by(sta=sta, chan=chan,
                                               time=time_epoch).first()
            return _row_to_dict(row) if row else None

    def get_instrument(self, inid: int) -> dict | None:
        with Session(self._engine) as s:
            row = s.query(kb.Instrument).filter_by(inid=inid).first()
            return _row_to_dict(row) if row else None

    def add_instrument_and_sensor(self, inst: dict, sensor: dict) -> int:
        """Insert an instrument row (new inid) and a sensor row pointing at
        it — e.g. cloning an array element's metadata for its FK beam.
        Returns the new inid."""
        c_inst = {c.key for c in kb.Instrument.__table__.columns}
        c_sen = {c.key for c in kb.Sensor.__table__.columns}
        with Session(self._engine) as s:
            inid = _next_id(s, 'instrument', 'inid')
            d = {k: v for k, v in inst.items() if k in c_inst}
            d['inid'] = inid
            d.setdefault('lddate', _now_lddate())
            s.add(kb.Instrument(**d))
            s.flush()
            e = {k: v for k, v in sensor.items() if k in c_sen}
            e['inid'] = inid
            e.setdefault('lddate', _now_lddate())
            s.add(kb.Sensor(**e))
            s.commit()
        return inid

    # Tables the Save dialog's change summary compares
    _SUMMARY_TABLES = ('Site', 'Sitechan', 'Sensor', 'Instrument', 'Wfdisc',
                       'Wftag', 'Arrival', 'Detection', 'Origin', 'Event',
                       'Assoc', 'Origerr', 'Netmag', 'Stamag', 'Amplitude',
                       'Remark')

    def table_snapshot(self) -> dict:
        """{table: (key columns, {key tuple: row dict})} for the change-
        summary tables (primary key, else all columns, as the identity).
        Read-only."""
        out = {}
        with Session(self._engine) as s:
            for name in self._SUMMARY_TABLES:
                tbl = getattr(kb, name)
                t = tbl.__table__
                pks = [c.name for c in t.primary_key.columns] or \
                      [c.name for c in t.columns]
                try:
                    rows = [_row_to_dict(r) for r in s.query(tbl).all()]
                except Exception:
                    s.rollback()      # table absent in this file — keep
                    continue          # the session clean for the rest
                out[t.name] = (pks, {tuple(r.get(k) for k in pks): r
                                     for r in rows})
        return out

    def get_prefor_orids(self) -> set:
        """Origins that some event names as its preferred origin."""
        with Session(self._engine) as s:
            return {int(r[0]) for r in s.query(kb.Event.prefor).all()
                    if r[0] is not None and int(r[0]) > 0}

    def delete_unassociated_arrivals(self, arids) -> int:
        """Of *arids*, delete those no longer associated with any origin,
        together with their amplitude / stamag / assoc / detection rows.
        Returns the number of arrivals deleted."""
        arids = sorted({int(a) for a in arids})
        if not arids:
            return 0
        with Session(self._engine) as s:
            still = set()
            for i in range(0, len(arids), 500):
                still |= {int(r[0]) for r in s.query(kb.Assoc.arid).filter(
                    kb.Assoc.arid.in_(arids[i:i + 500])).all()}
            orphans = [a for a in arids if a not in still]
            for i in range(0, len(orphans), 500):
                chunk = orphans[i:i + 500]
                for tbl in (kb.Amplitude, kb.Stamag, kb.Assoc, kb.Detection,
                            kb.Arrival):
                    s.query(tbl).filter(tbl.arid.in_(chunk)).delete(
                        synchronize_session=False)
            s.commit()
        return len(orphans)

    def execute_cascade(self, c: dict):
        """Run a Metadata-dialog cascade plan in ONE transaction, in
        dependency order: assoc pairs → amplitude → detection/arrival →
        stamag/netmag → origerr/origin → event (delete or new prefor) →
        wfdisc.  *c* holds assoc_pairs, ampids, arids, stamag_keys, magids,
        orids, evids_delete, prefor_updates {evid: (old, new)}, wfids."""
        def _chunks(ids, size=500):
            ids = [int(x) for x in ids]
            for i in range(0, len(ids), size):
                yield ids[i:i + size]

        def _bulk_del(s, model, col, ids):
            for chunk in _chunks(ids):
                s.query(model).filter(col.in_(chunk)).delete(
                    synchronize_session=False)

        with Session(self._engine) as s:
            try:
                _by_orid = {}
                for arid, orid in c.get('assoc_pairs', ()):
                    _by_orid.setdefault(int(orid), []).append(int(arid))
                for orid, arids in _by_orid.items():
                    for chunk in _chunks(arids):
                        s.query(kb.Assoc).filter_by(orid=orid).filter(
                            kb.Assoc.arid.in_(chunk)).delete(
                                synchronize_session=False)
                _bulk_del(s, kb.Amplitude, kb.Amplitude.ampid, c.get('ampids', ()))
                _bulk_del(s, kb.Detection, kb.Detection.arid, c.get('arids', ()))
                _bulk_del(s, kb.Arrival, kb.Arrival.arid, c.get('arids', ()))
                for magid, sta, arid in c.get('stamag_keys', ()):
                    s.query(kb.Stamag).filter_by(
                        magid=magid, sta=sta, arid=arid).delete(
                            synchronize_session=False)
                _bulk_del(s, kb.Netmag, kb.Netmag.magid, c.get('magids', ()))
                _bulk_del(s, kb.Origerr, kb.Origerr.orid, c.get('orids', ()))
                _bulk_del(s, kb.Origin, kb.Origin.orid, c.get('orids', ()))
                _bulk_del(s, kb.Event, kb.Event.evid, c.get('evids_delete', ()))
                for evid, (_, new_prefor) in (c.get('prefor_updates') or {}).items():
                    s.query(kb.Event).filter_by(evid=int(evid)).update(
                        {'prefor': int(new_prefor)})
                _bulk_del(s, kb.Wfdisc, kb.Wfdisc.wfid, c.get('wfids', ()))
                s.commit()
            except Exception:
                s.rollback()
                raise

    def on_write_commit(self, callback):
        """Call *callback()* after every commit that actually wrote rows
        (INSERT / UPDATE / DELETE) — read paths ending in an empty commit
        don't count.  Used for the project's unsaved-changes flag."""
        wrote = [False]
        writes = ("INSERT", "UPDATE", "DELETE", "REPLACE")

        def _on_exec(_conn, _cursor, statement, _params, _ctx, _many):
            if statement.lstrip()[:7].upper().startswith(writes):
                if not wrote[0]:
                    _dbg(3, f"  project: unsaved change ← "
                            f"{' '.join(statement.split())[:90]}")
                wrote[0] = True

        def _on_commit(_conn):
            if wrote[0]:
                callback()
            wrote[0] = False

        def _on_rollback(_conn):
            wrote[0] = False

        sa.event.listen(self._engine, "before_cursor_execute", _on_exec)
        sa.event.listen(self._engine, "commit", _on_commit)
        sa.event.listen(self._engine, "rollback", _on_rollback)

    def delete_associations(self, orid: int):
        """Delete all assoc rows for a given origin."""
        with Session(self._engine) as s:
            s.query(kb.Assoc).filter_by(orid=orid).delete()
            s.commit()

    def update_origin_stats(self, orid: int, nass: int, ndef: int,
                            algorithm: str = '-'):
        """Update origin nass/ndef/algorithm after location."""
        self.update_origin(orid, nass=nass, ndef=ndef, algorithm=algorithm)

    # ── Origerr (location uncertainty) ────────────────────────────────────

    def write_origerr(self, orid: int, result):
        """Write or update an origerr row from a LocationResult."""
        with Session(self._engine) as s:
            # Delete existing row if present
            s.query(kb.Origerr).filter_by(orid=orid).delete()
            row = kb.Origerr(
                orid   = orid,
                sxx    = round(result.sxx,    4),
                syy    = round(result.syy,    4),
                szz    = result.szz,
                stt    = round(result.stt,    6),
                sxy    = round(result.sxy,    4),
                sxz    = result.sxz,
                syz    = result.syz,
                stx    = round(result.stx,    5),
                sty    = round(result.sty,    5),
                stz    = result.stz,
                sdobs  = round(result.sdobs,  3),
                smajax = round(result.smajax, 3),
                sminax = round(result.sminax, 3),
                strike = round(result.strike, 2),
                sdepth = result.sdepth,
                stime  = round(result.stime,  3),
                conf   = result.conf,
                commid = -1,
                lddate = _now_lddate(),
            )
            s.add(row)
            s.commit()

    def get_all_origerr(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Origerr).all()]

    def get_all_assoc(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Assoc).all()]

    def get_all_events(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Event).all()]

    # ── Flat-file bulk imports (origerr / assoc / event) ──────────────────

    # ── Netmag / Stamag / Amplitude ───────────────────────────────────────

    def get_all_netmag(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Netmag).all()]

    def get_all_stamag(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Stamag).all()]

    def save_network_mb(self, orid: int, evid: int, magtype: str,
                        magnitude: float, uncertainty: float, nsta: int,
                        stamags: list[dict], net: str = '-',
                        auth: str = 'GWV',
                        mmodel: str = '-',
                        set_origin_mb: bool = False) -> int:
        """
        Write a network magnitude and its station magnitudes atomically.

        CSS convention: netmag.magid is shared by all its stamag rows.
        A previous netmag of the same (orid, magtype, auth) — and its
        stamag rows — is replaced, so re-accepting supersedes cleanly.
        With set_origin_mb the origin row's mb/mbid are updated too
        (the caller decides which magtype is "the" origin mb).

        stamags: dicts with keys ampid, sta, arid, phase, delta,
                 magnitude, magres, magdef ('d' defining / 'n' not).
        Returns the new magid.
        """
        magtype = magtype[:6]
        with Session(self._engine) as s:
            # Supersede previous solution for this orid/magtype/auth
            old = s.query(kb.Netmag).filter_by(
                orid=orid, magtype=magtype, auth=auth).all()
            for om in old:
                if _DEBUG: print(f"  [DB] netmag SUPERSEDE magid={om.magid} "
                                 f"orid={orid} {magtype}")
                s.query(kb.Stamag).filter_by(magid=om.magid).delete()
                s.delete(om)

            magid = _next_id(s, 'netmag', 'magid')
            s.add(kb.Netmag(
                magid=magid, net=net[:8], orid=orid, evid=evid,
                magtype=magtype, nsta=nsta,
                magnitude=round(float(magnitude), 2),
                uncertainty=round(float(uncertainty), 2)
                            if uncertainty is not None else -1.0,
                auth=auth, commid=-1,
            ))
            for sm in stamags:
                s.add(kb.Stamag(
                    magid=magid,
                    ampid=int(sm.get('ampid', -1)),
                    sta=sm['sta'][:6],
                    arid=int(sm['arid']),
                    orid=orid, evid=evid,
                    phase=str(sm.get('phase', '-'))[:8],
                    delta=round(float(sm.get('delta', -1.0)), 3),
                    magtype=magtype,
                    magnitude=round(float(sm['magnitude']), 2),
                    uncertainty=-1.0,
                    magres=round(float(sm.get('magres', -999.0)), 2),
                    magdef=sm.get('magdef', 'd'),
                    mmodel=mmodel[:15],
                    auth=auth, commid=-1,
                ))
            if set_origin_mb:
                orow = s.query(kb.Origin).filter_by(orid=orid).first()
                if orow:
                    orow.mb = round(float(magnitude), 2)
                    orow.mbid = magid
            if _DEBUG:
                print(f"  [DB] netmag INSERT magid={magid} orid={orid} "
                      f"{magtype}={magnitude:.2f} nsta={nsta} "
                      f"({len(stamags)} stamag rows)")
            s.commit()
            return int(magid)

    def get_assocs_for_orid(self, orid: int) -> list[dict]:
        """Assoc rows for *orid*."""
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in
                    s.query(kb.Assoc).filter_by(orid=orid).all()]

    def get_all_amplitude(self) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in s.query(kb.Amplitude).all()]

    def get_amplitudes_for_arid(self, arid: int,
                                amptype: str = None) -> list[dict]:
        """Amplitude rows linked to *arid*, optionally filtered by amptype."""
        with Session(self._engine) as s:
            q = s.query(kb.Amplitude).filter_by(arid=arid)
            if amptype is not None:
                q = q.filter_by(amptype=amptype[:8])
            return [_row_to_dict(r) for r in q.all()]

    def update_amplitude(self, ampid: int, fields: dict):
        """Update individual fields on an amplitude row (re-measurement)."""
        with Session(self._engine) as s:
            row = s.query(kb.Amplitude).filter_by(ampid=ampid).first()
            if row:
                if _DEBUG: print(f'  [DB] amplitude UPDATE ampid={ampid} '
                                 f'fields={list(fields)}')
                for k, v in fields.items():
                    setattr(row, k, v)
                row.lddate = _now_lddate()
                s.commit()

    def delete_amplitude(self, ampid: int):
        """Delete a single amplitude row by ampid.  Cascades to stamag
        rows that were computed from it (stamag.ampid); the parent
        netmag is left for the analyst to recompute."""
        with Session(self._engine) as s:
            n_sm = s.query(kb.Stamag).filter_by(ampid=int(ampid)).delete()
            s.query(kb.Amplitude).filter_by(ampid=int(ampid)).delete()
            s.commit()
        if _DEBUG: print(f"  [DB] amplitude DELETE ampid={ampid}"
                         + (f" (+{n_sm} stamag)" if n_sm else ""))

    def delete_netmag(self, magid: int):
        """Delete a netmag row and its stamag children by magid."""
        with Session(self._engine) as s:
            n_sm = s.query(kb.Stamag).filter_by(magid=int(magid)).delete()
            s.query(kb.Netmag).filter_by(magid=int(magid)).delete()
            s.commit()
        print(f"  [DB] netmag DELETE magid={magid} (+{n_sm} stamag)")

    def delete_stamag(self, magid: int, sta: str, arid: int):
        """Delete a single stamag row by its primary key.  The parent
        netmag is left for the analyst to recompute."""
        with Session(self._engine) as s:
            s.query(kb.Stamag).filter_by(
                magid=int(magid), sta=str(sta), arid=int(arid)).delete()
            s.commit()
        if _DEBUG: print(f"  [DB] stamag DELETE magid={magid} "
                         f"sta={sta} arid={arid}")

    def delete_magnitudes_for_orid(self, orid: int) -> tuple[int, int]:
        """Cascade: delete all netmag and stamag rows tied to *orid*.
        Stamag rows are caught both by their own orid and by the magids
        of the deleted netmags (imports sometimes leave stamag.orid
        unset).  Returns (n_netmag, n_stamag) deleted."""
        orid = int(orid)
        with Session(self._engine) as s:
            magids = [int(r[0]) for r in
                      s.query(kb.Netmag.magid).filter_by(orid=orid).all()]
            n_sm = s.query(kb.Stamag).filter(
                (kb.Stamag.orid == orid)
                | kb.Stamag.magid.in_(magids)).delete(
                    synchronize_session=False)
            n_nm = s.query(kb.Netmag).filter_by(orid=orid).delete(
                synchronize_session=False)
            s.commit()
        if n_nm or n_sm:
            print(f"  [DB] magnitude CASCADE orid={orid}: "
                  f"{n_nm} netmag, {n_sm} stamag deleted")
        return n_nm, n_sm

    def add_amplitude(self, arid: int, amp: float,
                      per: float = -1.0, amptime: float = -1.0,
                      amptype: str = '-', units: str = '-',
                      snr: float = -1.0, start_: float = -1.0,
                      duration: float = -1.0, chan: str = '-') -> int:
        """
        Insert a CSS amplitude row linked to *arid*.

        Parameters
        ----------
        arid    : arrival ID this amplitude belongs to
        amp     : amplitude value (units depend on method)
        per     : period or positive-phase duration in seconds (-1 = unknown)
        amptime : epoch time of the amplitude peak
        amptype : CSS amptype string ('AML', 'Av', 'Ad', 'PIMP', 'DINT', …)
        units   : physical unit string ('nm', 'nm/s', 'Pa', 'Pa·s', 'nm·s', …)
        snr     : signal-to-noise ratio (-1 = not computed)
        start_  : start of measurement window (epoch, note trailing underscore)
        duration: window duration in seconds
        chan    : channel code

        Returns the new ampid.
        """
        with Session(self._engine) as s:
            ampid = _next_id(s, 'amplitude', 'ampid')
            row = kb.Amplitude(
                ampid     = ampid,
                arid      = arid,
                parid     = -1,
                chan      = chan[:8] if chan else '-',
                amp       = round(float(amp), 6),
                per       = round(float(per), 4) if per > 0 else -1.0,
                snr       = round(float(snr), 3) if snr > 0 else -1.0,
                amptime   = round(float(amptime), 3) if amptime > 0 else -1.0,
                time      = round(float(start_), 3) if start_ > 0 else -1.0,
                duration  = round(float(duration), 3) if duration > 0 else -1.0,
                deltaf    = -1.0,
                amptype   = amptype[:8] if amptype else '-',
                units     = units[:15] if units else '-',
                clip      = 'n',
                inarrival = -1,
                auth      = 'GWV',
                lddate    = _now_lddate(),
            )
            s.add(row)
            s.commit()
            if _DEBUG:
                print(f'  [DB] amplitude INSERT ampid={ampid} arid={arid} '
                      f'amp={amp:.4g} {units} amptype={amptype}')
            return ampid

    def get_netmag_for_origin(self, orid: int) -> list[dict]:
        with Session(self._engine) as s:
            return [_row_to_dict(r) for r in
                    s.query(kb.Netmag).filter_by(orid=orid).all()]

    def import_netmag(self, rows: list[dict]) -> int:
        """Import netmag rows. Returns count inserted."""
        n = 0
        with Session(self._engine) as s:
            for r in rows:
                magid = _next_id(s, 'netmag', 'magid')
                row = kb.Netmag(
                    magid       = magid,
                    net         = str(r.get('net', '-')).strip() or '-',
                    orid        = int(r.get('orid', -1)),
                    evid        = int(r.get('evid', -1)),
                    magtype     = str(r.get('magtype', '-')).strip(),
                    nsta        = int(r.get('nsta', -1)),
                    magnitude   = float(r.get('magnitude', -999.0)),
                    uncertainty = float(r.get('uncertainty', -999.0)),
                    auth        = str(r.get('auth', '-')).strip(),
                    commid      = -1,
                    lddate      = _now_lddate(),
                )
                s.add(row)
                s.flush()
                n += 1
            s.commit()
        return n

    # ── Bulletin import (convenience wrapper) ─────────────────────────────

    def import_bulletin_event(self, origin_dict, arrival_rows,
                              assoc_rows, netmag_rows=None) -> int:
        """Import a complete bulletin event.

        Parameters
        ----------
        origin_dict : dict with lat, lon, depth, time, auth, etype, mb, ms, ml, nass, ndef
        arrival_rows : list[dict] — CSS arrival dicts
        assoc_rows : list[dict] — {arid_placeholder, phase, sta, delta, seaz, esaz, timeres}
        netmag_rows : list[dict] — {magtype, magnitude, uncertainty, nsta, auth, net}

        Returns the new orid.
        """
        # 1. Create origin
        orid = self.add_origin(
            lat        = float(origin_dict.get('lat', 0)),
            lon        = float(origin_dict.get('lon', 0)),
            depth      = float(origin_dict.get('depth', 0)),
            time_epoch = float(origin_dict.get('time', 0)),
            auth       = str(origin_dict.get('auth', 'ISC')),
            etype      = str(origin_dict.get('etype', '-')),
            nass       = int(origin_dict.get('nass', 0)),
            ndef       = int(origin_dict.get('ndef', 0)),
        )

        # Update mb/ms/ml on the origin row directly
        _mag_update = {}
        for k in ('mb', 'ms', 'ml'):
            v = origin_dict.get(k)
            if v is not None and v != -999.0:
                _mag_update[k] = float(v)
        if _mag_update:
            self.update_origin(orid, **_mag_update)

        # 2. Import arrivals — need to map placeholder indices to real arids.
        # Batched: one dup-check query, one arid block, one commit — the
        # old per-row SELECT + flush + lastid round-trips made a several-
        # hundred-event bulletin import take minutes.
        arid_map = {}   # placeholder_idx → real arid
        n_arr = 0
        with Session(self._engine) as s:
            # Preload potential duplicates in one query:
            # (sta, chan, iphase, auth) → [(time, arid), …]
            _dup = {}
            _stas = {str(r.get('sta', '')).strip() for r in arrival_rows}
            _times = [float(r.get('time', 0)) for r in arrival_rows]
            if _stas and _times:
                for ex in s.query(kb.Arrival).filter(
                        kb.Arrival.sta.in_(_stas),
                        kb.Arrival.time >= min(_times) - 1.0,
                        kb.Arrival.time <= max(_times) + 1.0):
                    _dup.setdefault(
                        (ex.sta, ex.chan, ex.iphase, ex.auth),
                        []).append((float(ex.time), int(ex.arid)))

            _arid0 = None   # first arid of the locally-assigned block
            _arid = None
            for i, r in enumerate(arrival_rows):
                _sta  = str(r.get('sta', '')).strip()
                _time = float(r.get('time', 0))
                _chan  = str(r.get('chan', '-')).strip()
                _iph  = str(r.get('iphase', '?')).strip()
                _auth = str(r.get('auth', 'ISC')).strip()

                # Check for existing arrival (skip duplicates)
                existing = next(
                    (a for t, a in _dup.get((_sta, _chan, _iph, _auth), ())
                     if abs(t - _time) < 0.01), None)
                if existing is not None:
                    arid_map[i] = existing
                    continue

                if _arid is None:
                    _arid0 = _arid = _next_id(s, 'arrival', 'arid')
                else:
                    _arid += 1
                arid = _arid
                row = kb.Arrival(
                    sta     = _sta,
                    time    = _time,
                    arid    = arid,
                    jdate   = int(r.get('jdate', -1)),
                    stassid = -1,
                    chanid  = -1,
                    chan     = _chan,
                    iphase  = _iph,
                    stype   = '-',
                    deltim  = float(r.get('deltim', -1.0)),
                    azimuth = float(r.get('azimuth', -1.0)),
                    delaz   = float(r.get('delaz', -1.0)),
                    slow    = float(r.get('slow', -1.0)),
                    delslo  = -1.0,
                    ema     = -1.0,
                    rect    = -1.0,
                    amp     = float(r.get('amp', -1.0)),
                    per     = float(r.get('per', -1.0)),
                    logat   = -999.0,
                    clip    = 'n',
                    fm      = '-',
                    snr     = float(r.get('snr', -1.0)),
                    qual    = '-',
                    auth    = _auth,
                    commid  = -1,
                    lddate  = _now_lddate(),
                )
                s.add(row)
                # Register in the dup map so identical rows later in this
                # same batch dedupe too (old per-row flush behavior).
                _dup.setdefault((_sta, _chan, _iph, _auth),
                                []).append((_time, arid))
                arid_map[i] = arid
                n_arr += 1

            # _next_id already advanced lastid to _arid0; bump it to the
            # last locally-assigned arid of the block.
            if _arid is not None and _arid > _arid0:
                _bump_lastid(s, 'arrival.arid', _arid)

            # 3. Create assoc rows — same session/commit.  The orid was
            # just created, so no assoc for it can pre-exist; only guard
            # against duplicate arids within this batch.
            _assoc_seen = set()
            for a in assoc_rows:
                idx = a.get('_arr_idx', -1)
                arid = arid_map.get(idx)
                if arid is None or arid in _assoc_seen:
                    continue
                _assoc_seen.add(arid)
                s.add(kb.Assoc(
                    arid    = arid,
                    orid    = orid,
                    sta     = str(a.get('sta', '')),
                    phase   = str(a.get('phase', '?')),
                    belief  = -1.0,
                    delta   = round(float(a.get('delta', -1.0)), 3),
                    seaz    = round(float(a.get('seaz', -1.0)), 2),
                    esaz    = round(float(a.get('esaz', -1.0)), 2),
                    timeres = round(float(a.get('timeres', -999.0)), 3),
                    timedef = ('d' if float(a.get('timeres', -999.0))
                               != -999.0 else '-'),
                    azres   = -999.0,
                    azdef   = '-',
                    slores  = -999.0,
                    slodef  = '-',
                    emares  = -999.0,
                    wgt     = -1.0,
                    vmodel  = '-',
                    commid  = -1,
                    lddate  = _now_lddate(),
                ))
            s.commit()

        # 4. Import netmag rows
        if netmag_rows:
            for nm in netmag_rows:
                nm['orid'] = orid
            self.import_netmag(netmag_rows)

        if _DEBUG:
            print(f"  import_bulletin_event: orid={orid} "
                  f"arrivals={n_arr} assoc={len(assoc_rows)} "
                  f"netmag={len(netmag_rows or [])}")
        self.fill_regions()
        return orid


# ── Utility ────────────────────────────────────────────────────────────────────

def _row_to_dict(row) -> dict:
    """Convert a SQLAlchemy ORM row to a plain dict."""
    if row is None:
        return {}
    return {c.key: getattr(row, c.key)
            for c in sa.inspect(row).mapper.column_attrs}
