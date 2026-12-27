# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/project.py — Project create, open, close, and session-state persistence.

A project is a directory containing:
  project.json   — metadata + session state
  project.db     — SQLite CSS database (or pointer to remote DB)

Projects are optional.  The tool runs fully without one; a project
enables pick persistence, session restore, and wfdisc output.
"""

from gwv.constants import dbg as _dbg
import os
import json
import shutil
from dataclasses import dataclass, field, asdict
from typing import Optional

from .db import GWVDatabase


# ── Session state schema ───────────────────────────────────────────────────────

@dataclass
class SessionState:
    """Everything restored when a project is reopened."""
    freqmin:        float         = 0.5
    freqmax:        float         = 5.0
    visible_lanes:  int           = 5
    velocity:       float         = 340.0
    remove_response: bool         = False
    resp_output:    str           = "VEL"
    resp_stas:      list          = field(default_factory=list)  # stations with resp removal ON
    xlim:           Optional[list] = None    # [x0, x1] epoch floats
    scroll_pos:     int           = 0
    n_show:         int           = 9999
    event_lat:      Optional[float] = None
    event_lon:      Optional[float] = None
    event_time:     Optional[float] = None   # epoch
    event_label:    str           = ""
    event_depth:    float         = 0.0     # km
    loaded_files:   list          = field(default_factory=list)  # file paths
    orid:           Optional[int]  = None     # active CSS origin orid
    waveform_format: str           = "sac"    # "sac" or "asdf"


# ── Project schema ─────────────────────────────────────────────────────────────

@dataclass
class Project:
    """
    Represents an open project.  Holds the DB connection and session state.
    """
    path:         str              # absolute path to project directory
    name:         str              = ""
    author:       str              = ""
    created:      str              = ""           # ISO date string
    db_url:       str              = ""           # SQLAlchemy connection string
    session:      SessionState     = field(default_factory=SessionState)
    db:           Optional[GWVDatabase] = field(default=None, repr=False)
    uses_workcopy: bool            = False  # SQLite: session writes go to
                                            # .project.db.work until Save
    dirty:        bool             = False  # unsaved changes exist

    @property
    def json_path(self) -> str:
        return os.path.join(self.path, "project.json")

    @property
    def db_path(self) -> str:
        return os.path.join(self.path, "project.db")


# ── Public API ─────────────────────────────────────────────────────────────────

def new_project(directory: str, name: str, author: str = "") -> Project:
    """
    Create a new project at *directory*.
    Creates the directory if it doesn't exist.
    Returns an open Project with an initialized DB.
    """
    os.makedirs(directory, exist_ok=True)
    os.makedirs(os.path.join(directory, "waveforms"),  exist_ok=True)
    os.makedirs(os.path.join(directory, "metadata"),   exist_ok=True)

    db_url = f"sqlite:///{os.path.join(directory, 'project.db')}"
    # Initialize the saved DB's schema once, then work on a working copy —
    # session edits must not touch project.db until Save Project.
    GWVDatabase(db_url).close()
    from .workcopy import make_working_copy
    wpath = make_working_copy(directory)
    db = GWVDatabase(f"sqlite:///{wpath}")

    proj = Project(
        path    = os.path.abspath(directory),
        name    = name,
        author  = author,
        created = _iso_now(),
        db_url  = db_url,
        db      = db,
        uses_workcopy = True,
    )
    _install_dirty_listener(proj)
    _save_json(proj)
    return proj


def open_project(directory: str, recover_work: bool = False) -> Project:
    """
    Open an existing project.  Reads project.json, connects to DB,
    and returns a Project with restored SessionState.
    Raises FileNotFoundError if project.json is missing.

    SQLite projects connect to a WORKING COPY (.project.db.work) — the
    saved project.db is never opened for writing during the session.
    recover_work=True reuses an existing working copy (crash recovery,
    session starts dirty) instead of taking a fresh copy of project.db.
    Remote (non-SQLite) db_url keeps live-write behavior
    (uses_workcopy=False; the open dialog shows a one-time notice).
    """
    json_path = os.path.join(directory, "project.json")
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"No project.json found in {directory}")

    with open(json_path) as f:
        data = json.load(f)

    sess_data = data.get("session", {})
    session   = SessionState(**{
        k: v for k, v in sess_data.items()
        if k in SessionState.__dataclass_fields__
    })

    # Projects are self-contained folders: a SQLite project's database is
    # ALWAYS this folder's project.db.  Older project.json files recorded an
    # absolute path, so a copied/moved project used to open — and write
    # live to — the ORIGINAL folder's database (and showed the "remote
    # database" notice).  Only non-SQLite URLs are genuinely remote.
    stored = data.get("db_url") or ""
    _local = (not stored) or stored.startswith("sqlite")
    db_url = (f"sqlite:///{os.path.join(directory, 'project.db')}" if _local
              else stored)
    old_root = (os.path.dirname(stored[len("sqlite:///"):])
                if stored.startswith("sqlite:///") else None)
    session.loaded_files = _rebase_paths(session.loaded_files or [],
                                         old_root, directory)
    _recovered = False
    if _local:
        from .workcopy import make_working_copy, work_path
        if recover_work and os.path.exists(work_path(directory)):
            wpath = work_path(directory)
            _recovered = True
        else:
            wpath = make_working_copy(directory)
        db = GWVDatabase(f"sqlite:///{wpath}")
    else:
        db = GWVDatabase(db_url)

    proj = Project(
        path    = os.path.abspath(directory),
        name    = data.get("name", ""),
        author  = data.get("author", ""),
        created = data.get("created", ""),
        db_url  = db_url,
        session = session,
        db      = db,
        uses_workcopy = _local,
        dirty   = _recovered,
    )
    proj.recovered = _recovered
    if _local:
        _install_dirty_listener(proj)
    return proj


def _rebase_paths(paths, old_root, directory):
    """Project-internal file paths → this project folder.  Relative paths
    (how they are saved now) resolve against *directory*; absolute paths
    under the folder an older project.json was saved in (*old_root*) are
    re-rooted, so a copied/moved project loads its OWN waveforms.  Paths
    outside the project (external data) are left alone."""
    out = []
    new_root = os.path.abspath(directory)
    old = os.path.normpath(old_root) if old_root else None
    for f in paths:
        if not f:
            continue
        if not os.path.isabs(f):
            out.append(os.path.normpath(os.path.join(new_root, f)))
        elif old and os.path.normpath(f).startswith(old + os.sep):
            out.append(os.path.join(new_root, os.path.relpath(f, old)))
        else:
            out.append(f)
    if old and old != new_root and out != list(paths):
        print(f"  open_project: re-rooted project paths {old} → {new_root}")
    return out


def _install_dirty_listener(proj: Project):
    """Mark the project dirty on every DB commit.  Installed AFTER
    GWVDatabase.__init__ so schema creation and the orphan-detection
    purge (both against the working copy) don't count as user edits."""
    # Only commits that actually WROTE something count: several read paths
    # end with a no-op commit (e.g. fill_regions on every Event Bar
    # refresh), which flagged a freshly opened, untouched project as
    # changed ("discard changes?" on close).
    try:
        proj.db.on_write_commit(lambda: setattr(proj, 'dirty', True))
    except Exception as exc:
        print(f"  project: dirty-tracking listener failed: {exc}")


def _clear_fdsn_cache():
    """Delete FDSN MiniSEED scratch files — called after a successful project save."""
    fdsn_dir = os.path.join(os.path.expanduser("~"), ".cache", "gwv", "fdsn")
    if os.path.isdir(fdsn_dir):
        try:
            shutil.rmtree(fdsn_dir)
        except Exception as exc:
            print(f"  cache clear: {exc}")


# ── Trace provenance ──────────────────────────────────────────────────────────

_PROVENANCE_FILE = "trace_provenance.json"


def _saved_traces():
    """Every trace the project keeps: the viewer's plus the hidden ones
    ('x' with a project open hides — only Metadata wfdisc Delete removes)."""
    from .. import state as _st
    return (list(_st.state.get("unique_traces", []))
            + list(_st.state.get("hidden_traces") or []))


def _write_provenance(proj: Project):
    """Write trace_provenance.json from the current unique_traces + state
    (hidden traces too, with visible=False)."""
    from .. import state as _st
    from ..dsp import slot_id as _sid
    import zlib
    from datetime import datetime

    unique = _saved_traces()
    if not unique:
        return
    _hidden_ids = {id(tr) for tr in _st.state.get("hidden_traces") or []}

    db = _st._db[0]
    # Build wfid lookup: (sta, chan, loc, starttime_rounded) → wfid.
    # Row chans may carry a packed loc code ('BHZ00' — written when two
    # locs of the same sta/chan conflict); split it so the key carries
    # the real chan plus loc.
    from ..datasources.wfdisc_source import split_chan_loc as _scl
    _wfid_map = {}
    if db is not None:
        try:
            for r in db.get_wfdisc_rows():
                _cb, _lb = _scl(str(r.get('chan', '')).strip())
                key = (str(r.get('sta', '')).strip(), _cb, _lb,
                       round(float(r.get('time', 0)), 1))
                _wfid_map[key] = int(r.get('wfid', -1))
        except Exception:
            pass

    slots = []
    _seen_sids = set()
    _seen_objs = set()
    for tr in unique:
        if id(tr) in _seen_objs:
            continue   # the same trace object listed twice — save once
        _seen_objs.add(id(tr))
        sid = _sid(tr)
        if sid in _seen_sids:
            # a DIFFERENT trace sharing a slot id: give it its own id and
            # save it — skipping it silently dropped it from provenance
            tr._slot_id = _st._next_slot_id[0]
            _st._next_slot_id[0] += 1
            print(f"  provenance: duplicate slot id {sid} on "
                  f"{tr.stats.station}.{tr.stats.channel} — re-stamped {tr._slot_id}")
            sid = tr._slot_id
        _seen_sids.add(sid)
        sta = tr.stats.station
        chan = tr.stats.channel
        net = tr.stats.network
        loc = tr.stats.location or ""
        t0 = float(tr.stats.starttime)
        t1 = float(tr.stats.endtime)

        # Match to wfid — loc-aware first, loc-blind row as fallback
        # (rows only carry the packed loc when a conflict forced it)
        _t0r = round(t0, 1)
        wfid = _wfid_map.get((sta, chan, (loc or '').strip(), _t0r),
                             _wfid_map.get((sta, chan, '', _t0r), -1))

        # Source file
        source_file = getattr(tr, '_file_path', '') or ''
        actual = getattr(tr, '_actual_wf_path', '')
        if actual:
            source_file = actual
        source_type = "sac"
        ext = os.path.splitext(source_file)[1].lower() if source_file else ""
        if ext in ('.mseed', '.seed', '.miniseed'):
            source_type = "mseed"
        elif ext == '.wfdisc':
            source_type = "wfdisc"

        # Per-slot filter
        _filt = _st._slot_filter.get(sid)
        fmin = _filt[0] if _filt else _st.state.get("freqmin", 0.0)
        fmax = _filt[1] if _filt else _st.state.get("freqmax", 0.0)

        # Response state
        resp_stas = _st.state.get("resp_stas") or set()
        resp_removed = bool(_st.state.get("remove_response") and sta in resp_stas)
        resp_output = _st.state.get("resp_output", "VEL")

        # Scale
        scale = _st._trace_scales.get(sid, 1.0)

        # Coordinates
        stla = stlo = stel = 0.0
        try:
            stla = float(tr.stats.sac.get("stla", 0.0))
            stlo = float(tr.stats.sac.get("stlo", 0.0))
            stel = float(tr.stats.sac.get("stel", 0.0))
        except (AttributeError, TypeError):
            pass

        # Checksum: CRC32 of first 1000 raw samples
        checksum = ""
        try:
            raw = tr.data[:1000] if hasattr(tr.data, '__len__') and len(tr.data) >= 1000 else tr.data
            checksum = format(zlib.crc32(raw.tobytes()) & 0xFFFFFFFF, '08x')
        except Exception:
            pass

        # Collect arids of picks on this slot
        slot_arids = []
        for p in _st._db_picks:
            if p.get('slot_id') == sid and p.get('arid') is not None:
                slot_arids.append(p['arid'])

        slots.append({
            "slot_id":       sid,
            "wfid":          wfid,
            "sta":           sta,
            "chan":           chan,
            "net":           net,
            "loc":           loc,
            "starttime":     t0,
            "endtime":       t1,
            "npts":          tr.stats.npts,
            "samprate":      tr.stats.sampling_rate,
            "source_file":   source_file,
            "source_type":   source_type,
            "freqmin":       fmin,
            "freqmax":       fmax,
            "resp_removed":  resp_removed,
            "resp_output":   resp_output,
            "scale":         scale,
            "visible":       id(tr) not in _hidden_ids,
            "stla":          stla,
            "stlo":          stlo,
            "stel":          stel,
            "checksum":      checksum,
            "picks":         slot_arids,
        })

    prov = {
        "version":      1,
        "next_slot_id": _st._next_slot_id[0],
        "created":      getattr(proj, '_prov_created', None)
                        or datetime.utcnow().isoformat() + "Z",
        "modified":     datetime.utcnow().isoformat() + "Z",
        "slots":        slots,
    }
    # Store created time for subsequent saves in this session
    proj._prov_created = prov["created"]

    prov_path = os.path.join(proj.path, _PROVENANCE_FILE)
    try:
        with open(prov_path, 'w') as f:
            json.dump(prov, f, indent=2)
        print(f"  trace_provenance.json: {len(slots)} slot(s) written")
    except Exception as exc:
        print(f"  provenance write failed: {exc}")


def load_provenance(proj: Project) -> dict:
    """Read trace_provenance.json and return the parsed dict, or empty."""
    prov_path = os.path.join(proj.path, _PROVENANCE_FILE)
    if not os.path.exists(prov_path):
        return {}
    try:
        with open(prov_path) as f:
            return json.load(f)
    except Exception as exc:
        print(f"  provenance read failed: {exc}")
        return {}


def apply_provenance(prov: dict):
    """Re-stamp slot_ids and per-slot state from a loaded provenance dict.

    Called after traces are loaded on project restore.  Matches traces
    to provenance slots by (sta, chan, starttime).  For duplicate slots
    (same trace data appearing multiple times in the provenance), creates
    trace copies so every provenance slot gets its own trace object.
    """
    from .. import state as _st

    if not prov or "slots" not in prov:
        return

    unique = _st.state.get("unique_traces", [])
    if not unique:
        return

    # Restore the counter
    _st._next_slot_id[0] = prov.get("next_slot_id", len(unique) + 1)

    # Index loaded traces by (net, sta, chan, loc, rounded_starttime) —
    # net AND loc are essential: two locs of the same sta/chan downloaded
    # for the same window (IU.TEIG.00.BHZ vs .10.BHZ) and same-named
    # stations in different networks (IU.TEIG Mexico vs Z7.TEIG Iceland)
    # are identical without them, and blind matching handed both slots
    # the same trace.  A second net/loc-blind index serves as fallback
    # for traces whose source format dropped those codes (CSS
    # wfdisc/binary) and old provenance files.
    _tr_by_key = {}
    _tr_by_key_blind = {}
    for tr in unique:
        t0k = round(float(tr.stats.starttime), 1)
        key = ((tr.stats.network or '').strip(), tr.stats.station,
               tr.stats.channel, (tr.stats.location or '').strip(), t0k)
        _tr_by_key.setdefault(key, []).append(tr)
        _tr_by_key_blind.setdefault(
            (tr.stats.station, tr.stats.channel, t0k), []).append(tr)

    # Track which keys have already had their original consumed
    _arid_to_slot = {}   # arid → slot_id from provenance picks lists
    _consumed = set()   # keys whose original trace has been used

    new_unique = []
    new_hidden = []    # slots saved with visible=False ('x' with a project open)
    matched = 0
    skipped_dup_sids = 0

    _seen_sids = set()

    for slot_entry in prov["slots"]:
        sid = slot_entry.get("slot_id")

        # Skip duplicate slot_ids in corrupted provenance files
        if sid in _seen_sids:
            skipped_dup_sids += 1
            continue
        _seen_sids.add(sid)

        sta = slot_entry.get("sta", "")
        chan = slot_entry.get("chan", "")
        loc = str(slot_entry.get("loc", "") or "").strip()
        s_net = str(slot_entry.get("net", "") or "").strip()
        t0 = round(slot_entry.get("starttime", 0), 1)
        key = (s_net, sta, chan, loc, t0)

        pool = _tr_by_key.get(key)
        if not pool:
            # Fallback: net/loc-blind (trace source dropped those codes,
            # e.g. CSS binary, or pre-loc provenance)
            key = (sta, chan, t0)
            pool = _tr_by_key_blind.get(key, [])
        if not pool:
            print(f"  apply_provenance: no trace for slot {sid} "
                  f"({sta}.{loc}.{chan} t={t0})")
            continue

        if id(pool[0]) not in _consumed:
            # First slot claiming this trace — use the original
            tr = pool[0]
            _consumed.add(id(tr))
        else:
            # Different slot_id for same trace data — copy so each slot
            # gets its own trace object (legitimate multi-slot use case)
            tr = pool[0].copy()

        # Restore identity the waveform source may have dropped (wfdisc
        # has no net/loc columns) — never overwrite a real header value.
        if not (tr.stats.location or '').strip() and loc:
            tr.stats.location = loc
        _p_net = str(slot_entry.get("net", "") or "").strip()
        if not (tr.stats.network or '').strip() and _p_net:
            tr.stats.network = _p_net

        tr._slot_id = sid
        _wfid = int(slot_entry.get("wfid", -1) or -1)
        if _wfid > 0:
            tr._wfid = _wfid   # wftag provenance lookups (lane → orid)
        if slot_entry.get("visible", True):
            new_unique.append(tr)
        else:
            new_hidden.append(tr)
        matched += 1

        # Restore per-slot filter
        fmin = slot_entry.get("freqmin", 0.0)
        fmax = slot_entry.get("freqmax", 0.0)
        global_fmin = _st.state.get("freqmin", 0.0)
        global_fmax = _st.state.get("freqmax", 0.0)
        # Any difference from the global filter is a real override — including
        # LP-only (fmin=0, fmax>0) and explicit no-filter (0, 0).
        if (fmin, fmax) != (global_fmin, global_fmax):
            _st._slot_filter[sid] = (fmin, fmax)

        # Restore per-slot scale
        scale = slot_entry.get("scale", 1.0)
        if scale != 1.0:
            _st._trace_scales[sid] = scale

        # Build arid → slot_id mapping from provenance picks list
        for arid in slot_entry.get("picks", []):
            _arid_to_slot[arid] = sid

    # Safety net: NEVER drop loaded traces that failed to match a
    # provenance slot (e.g. traces were cut/trimmed in-session after the
    # provenance was written, so file starttimes no longer line up).
    # Unmatched traces keep their data and get fresh slot ids — they only
    # lose per-slot filter/scale state.
    _matched_ids = {id(tr) for tr in new_unique + new_hidden}
    unmatched = [tr for tr in unique if id(tr) not in _matched_ids]
    # Fresh ids ABOVE every restored one.  (These traces already carry a
    # load-time id counted from 1 — dsp.slot_id() only READS it — which
    # collided with restored slots: two lanes sharing one id → one lane
    # blank, showing the other's scale, click highlighting the other, and
    # save then dropped the duplicate from provenance, so it recurred.)
    _st._next_slot_id[0] = max(_st._next_slot_id[0],
                               max((x for x in _seen_sids if isinstance(x, int)),
                                   default=0) + 1)
    for tr in unmatched:
        tr._slot_id = _st._next_slot_id[0]
        _st._next_slot_id[0] += 1
        new_unique.append(tr)
    if unmatched:
        print(f"  apply_provenance: {len(unmatched)} loaded trace(s) had no "
              f"provenance match — kept with fresh slot ids "
              f"({sorted({t.stats.station for t in unmatched})[:10]}…)")

    # Safety net: every lane must own a distinct slot id
    _ids = set()
    for tr in new_unique + new_hidden:
        _s = getattr(tr, '_slot_id', None)
        if _s in _ids or _s is None:
            tr._slot_id = _st._next_slot_id[0]
            _st._next_slot_id[0] += 1
            print(f"  apply_provenance: duplicate slot id {_s} on "
                  f"{tr.stats.station}.{tr.stats.channel} — re-stamped "
                  f"{tr._slot_id}")
        _ids.add(tr._slot_id)

    if new_unique:
        _st.state["unique_traces"] = new_unique
        _st.state["hidden_traces"] = new_hidden
    elif new_hidden:
        # Every slot was saved hidden — never open to an empty viewer
        _st.state["unique_traces"] = new_hidden
        _st.state["hidden_traces"] = []
    if new_hidden and new_unique:
        print(f"  apply_provenance: {len(new_hidden)} slot(s) restored hidden")

    # Store arid→slot mapping so load_db_picks can assign picks to
    # the correct slot on reload (critical for pure duplicates).
    _st.state["_prov_arid_to_slot"] = _arid_to_slot

    print(f"  apply_provenance: {matched} slots matched, "
          f"{skipped_dup_sids} duplicate slot_ids skipped, "
          f"{len(_arid_to_slot)} pick→slot mappings")


def save_project(proj: Project):
    """Persist current project.json with updated session state."""
    # Write waveforms — ASDF or wfdisc+SAC depending on session format
    if proj.session.waveform_format == "asdf":
        _write_project_asdf(proj)
    else:
        _write_project_wfdisc(proj)
    _save_json(proj)
    # Write trace provenance sidecar
    _write_provenance(proj)
    # Persist any accumulated FDSN inventory to instrument/sensor tables.
    # allowed_stas limits sensor row *insertion* to stations still in the
    # project (prevents resurrecting manually-deleted rows), but XML files
    # are always written for any station present in the inventory.
    from .. import state as _st
    if proj.db and _st._inventory[0] is not None:
        try:
            wfdisc_rows    = proj.db.get_wfdisc_rows()
            # wfdisc chans of co-located sensors are loc-packed (BHZ00);
            # the inventory channel is plain BHZ — allow both forms
            from ..datasources.wfdisc_source import split_chan_loc as _scl_s
            allowed_sc     = ({(r['sta'], r['chan']) for r in wfdisc_rows}
                              | {(r['sta'], _scl_s(r['chan'])[0])
                                 for r in wfdisc_rows}) or None
            tombstones     = _st.state.get("_sensor_tombstones") or None
            n = proj.db.populate_instrument_sensor_from_inventory(
                _st._inventory[0], proj.path,
                allowed_sta_chans=allowed_sc,
                tombstones=tombstones)
            if n:
                print(f"  save_project: wrote {n} new sensor row(s) to DB")
        except Exception as exc:
            print(f"  Warning: could not save instrument/sensor data: {exc}")
    # Flush session focal mechanisms (imported before the project existed)
    # into the project's focal_mechanisms.json — merge on (orid, strike1).
    _sess_fms = _st.state.get("focal_mechanisms") or []
    _deleted = _st.state.get("focal_deleted") or set()
    _fm_src = _st.state.get("fm_source") or {}
    if _sess_fms or _deleted or _fm_src:
        try:
            from .focal import load_focal_mechanisms, save_focal_mechanisms
            fm_data = load_focal_mechanisms(proj.path)
            mechs = fm_data.get("mechanisms", [])
            # Every mechanism has its own focid (an origin may have several):
            # add unsaved ones, drop deleted ones.
            _n0 = len(mechs)
            mechs = [m for m in mechs if m.get("focid") not in _deleted]
            _removed = _n0 - len(mechs)
            have = {m.get("focid") for m in mechs}
            new = [m for m in _sess_fms if m.get("focid") not in have]
            if _fm_src:
                fm_data.setdefault("fm_source", {}).update(_fm_src)
            if new or _removed or _fm_src:
                fm_data["mechanisms"] = mechs + new
                save_focal_mechanisms(proj.path, fm_data)
                print(f"  save_project: flushed {len(new)} session focal "
                      f"mechanism(s) to project, removed {_removed}")
            _deleted.clear()
        except Exception as exc:
            print(f"  Warning: could not save focal mechanisms: {exc}")
    # 3C Polarization Ring per-station parameters (ORID|STA.LOC|band|phase
    # → window/band) — sidecar, written only on Save like everything else
    try:
        _pp = _st.state.get("_pol3c_params") or {}
        _pp_path = os.path.join(proj.path, "pol3c_params.json")
        if _pp or os.path.exists(_pp_path):
            with open(_pp_path, "w") as _fh:
                json.dump(_pp, _fh, indent=1, sort_keys=True)
    except Exception as exc:
        print(f"  Warning: could not save 3C ring parameters: {exc}")
    # Point every wfdisc / arrival / sensor row at its sitechan row
    # (chanid) — rows written before their metadata existed get linked now
    if proj.db:
        try:
            _nc = proj.db.fill_chanids()
            if any(_nc.values()):
                print(f"  save_project: chanid links filled {_nc}")
        except Exception as exc:
            print(f"  Warning: chanid fill-in failed: {exc}")
    # Commit the working copy onto project.db (atomic os.replace via the
    # sqlite3 backup API) — the ONLY point where the saved DB changes.
    if proj.uses_workcopy:
        from .workcopy import commit_working_copy
        commit_working_copy(proj.path)
    proj.dirty = False
    # Data is now safely in waveforms/ — FDSN cache is no longer needed.
    _clear_fdsn_cache()


def close_project(proj: Project, discard: bool = True):
    """Close the DB connection and remove the working copy.

    Does NOT write project.json or the DB — closing without saving
    discards all session changes (call save_project first to keep them).
    """
    if proj.db:
        proj.db.close()
        proj.db = None
    if proj.uses_workcopy and discard:
        from .workcopy import discard_working_copy
        discard_working_copy(proj.path)


def sync_session_from_state(proj: Project):
    """
    Copy current runtime state into proj.session so it gets saved.
    Called by app.py before save_project().
    """
    from .. import state as _st
    s = proj.session
    s.freqmin        = _st.state.get("freqmin", 0.5)
    s.freqmax        = _st.state.get("freqmax", 5.0)
    s.visible_lanes  = _st.VISIBLE_LANES
    s.velocity       = _st.state.get("velocity", 340.0)
    s.remove_response = _st.state.get("remove_response", False)
    s.resp_output    = _st.state.get("resp_output", "VEL")
    s.resp_stas      = sorted(_st.state.get("resp_stas") or [])
    s.xlim           = list(_st._pending_xlim[0]) if _st._pending_xlim[0] else None
    s.scroll_pos     = _st.state.get("scroll_pos", 0)
    s.n_show         = _st.state.get("n_show", 9999)
    s.event_lat      = _st.state.get("event_lat")
    s.event_lon      = _st.state.get("event_lon")
    evt = _st.state.get("event_time")
    s.event_time     = float(evt) if evt is not None else None
    s.event_label    = _st.state.get("event_label", "")
    s.event_depth    = _st.state.get("event_depth", 0.0)
    s.loaded_files   = list(_st._loaded_source_files)
    s.orid           = _st.state.get("orid")
    s.waveform_format = _st.state.get("waveform_format", "sac")


def restore_session_to_state(proj: Project):
    """
    Apply proj.session back into runtime state.
    Called by app.py after open_project().
    """
    from .. import state as _st
    s = proj.session
    # 3C Polarization Ring per-station parameters (pol3c_params.json)
    try:
        _pp_path = os.path.join(proj.path, "pol3c_params.json")
        _st.state["_pol3c_params"] = (json.load(open(_pp_path))
                                      if os.path.exists(_pp_path) else {})
    except Exception as exc:
        print(f"  restore: 3C ring parameters unreadable: {exc}")
        _st.state["_pol3c_params"] = {}
    _st.state["freqmin"]         = s.freqmin
    _st.state["freqmax"]         = s.freqmax
    _st.VISIBLE_LANES            = s.visible_lanes
    from ..app import _sync_lanes_combo
    _sync_lanes_combo(s.visible_lanes)
    _st.state["velocity"]        = s.velocity
    _st.state["remove_response"]      = s.remove_response
    _st.state["resp_output"]          = s.resp_output
    _st.state["resp_stas"]            = set(s.resp_stas) if s.resp_stas else set()
    _st.state["_sensor_tombstones"]   = set()   # tombstones are session-scoped only
    _st.state["scroll_pos"]      = s.scroll_pos
    _st.state["n_show"]          = s.n_show
    # Restore origin — DB prefor is authoritative, session JSON is fallback.
    # Set state DIRECTLY — no signal emissions during restore.
    # origin_changed fires after redraw() completes, not here.
    _restored_lat   = s.event_lat
    _restored_lon   = s.event_lon
    _restored_time  = s.event_time
    _restored_depth = getattr(s, "event_depth", 0.0)
    _restored_label = s.event_label
    _restored_orid  = getattr(s, "orid", None)

    db = _st._db[0]
    if db is not None:
        try:
            preferred = db.get_preferred_origin()
            if preferred:
                _restored_lat   = float(preferred.get("lat",   0))
                _restored_lon   = float(preferred.get("lon",   0))
                _restored_time  = float(preferred.get("time",  0))
                _restored_depth = float(preferred.get("depth", 0))
                _restored_orid  = int(preferred.get("orid",   -1))
            else:
                # DB has no origins — clear event state regardless of JSON
                _restored_lat   = None
                _restored_lon   = None
                _restored_time  = None
                _restored_depth = 0.0
                _restored_orid  = None
        except Exception as _e:
            print(f"  restore: could not read preferred origin: {_e}")
            _restored_lat = _restored_lon = _restored_time = _restored_orid = None
            _restored_depth = 0.0

    from ..actions import set_event_quiet
    set_event_quiet(lat=_restored_lat, lon=_restored_lon,
                    depth=_restored_depth, label=_restored_label,
                    orid=_restored_orid)
    if _restored_time is not None:
        set_event_quiet(time=_restored_time)

    _st.state["waveform_format"] = getattr(s, "waveform_format", "sac")

    if s.xlim:
        _st._pending_xlim[0] = tuple(s.xlim)

    # Reload StationXML files from the project responses/ directory so that
    # instrument response removal works immediately without a fresh FDSN fetch.
    resp_dir = os.path.join(proj.path, "responses")
    if os.path.isdir(resp_dir):
        try:
            from obspy import read_inventory as _ri
            from ..dsp import merge_inventory as _mi
            combined = None
            for fname in os.listdir(resp_dir):
                if not fname.lower().endswith(".xml"):
                    continue
                fpath = os.path.join(resp_dir, fname)
                try:
                    inv = _ri(fpath)
                    combined = _mi(combined, inv)
                except Exception as _xe:
                    print(f"  restore: could not load {fname}: {_xe}")
            if combined is not None:
                _st._inventory[0] = combined
                n_ch = sum(len(st.channels) for net in combined for st in net)
                print(f"  restore: loaded {n_ch} channel response(s) from {resp_dir}")
        except Exception as exc:
            print(f"  restore: response reload failed: {exc}")

    # Merge CSS instrument-table responses (paz/fap files) into the session
    # inventory so pure-CSS3.0 projects get response removal on restore.
    try:
        from .css_response import merge_css_responses
        n_css = merge_css_responses(proj.db)
        if n_css:
            print(f"  restore: merged {n_css} CSS channel response(s)")
    except Exception as exc:
        print(f"  restore: CSS response merge failed: {exc}")


# ── Internal helpers ───────────────────────────────────────────────────────────

def _export_traces_to_waveforms(proj: Project, rows: list, waveforms_dir: str):
    """
    For every wfdisc row that points outside waveforms_dir, write the
    corresponding *in-memory* trace (from unique_traces) as a SAC file
    inside waveforms_dir and update the DB row.

    Using the in-memory traces ensures that trimmed/cut data is saved
    correctly — re-reading from the original source would discard cuts.

    This makes the project self-contained and means that if a wfdisc row was
    deleted (e.g. via the Metadata dialog), its trace simply has no SAC file
    to load on restore — it cannot come back as a ghost from a multi-trace
    container like a MiniSEED cache file.
    """
    from ..datasources.wfdisc_source import split_chan_loc as _scl

    wv_norm = os.path.normpath(waveforms_dir)

    # Build lookup from (sta, chan, rounded_starttime) → in-memory traces.
    # Keys are loc-blind (CSS rows have no loc column); when a row's chan
    # carries a packed loc code ('BHZ00'), _take/_peek below select the
    # loc-matching trace from the pool.
    unique = _saved_traces()   # hidden traces stay in the project
    _mem_traces: dict = {}
    for tr in unique:
        k = (tr.stats.station.strip(), tr.stats.channel.strip(),
             round(float(tr.stats.starttime), 1))
        _mem_traces.setdefault(k, []).append(tr)

    def _peek(pool, want_loc):
        """Loc-preferring, non-destructive pool lookup."""
        if not pool:
            return None
        if want_loc:
            for t in pool:
                if (t.stats.location or '').strip() == want_loc:
                    return t
        return pool[0]

    def _take(pool, want_loc):
        """Loc-preferring, consuming pool lookup."""
        if not pool:
            return None
        if want_loc:
            for i, t in enumerate(pool):
                if (t.stats.location or '').strip() == want_loc:
                    return pool.pop(i)
        return pool.pop(0)

    # Identify rows that need copying (not already local)
    rows_to_copy = []
    for row in rows:
        dir_  = str(row.get('dir',   '') or '').strip()
        dfile = str(row.get('dfile', '') or '').strip()
        if not dir_ or dir_ == '-' or not dfile or dfile == '-':
            rows_to_copy.append(row)
            continue
        if dfile.endswith('.wfdisc'):
            # Poisoned row from an old save bug (dfile pointed at the
            # project.wfdisc catalog itself) — re-export from memory.
            rows_to_copy.append(row)
            continue
        if os.path.normpath(dir_) == wv_norm or dir_ == '.':
            # Already local — but re-export if the in-memory trace no
            # longer matches the file extent (data cut/trimmed in-session
            # after the original export).  Without this the wfdisc and
            # provenance record the trimmed times while the file keeps the
            # old data, and provenance matching fails on the next restore.
            sta_  = str(row.get('sta',  '') or '').strip()
            chan_, loc_ = _scl(str(row.get('chan', '') or '').strip())
            t0_r  = round(float(row.get('time', 0)), 1)
            tr_m  = _peek(_mem_traces.get((sta_, chan_, t0_r), []), loc_)
            fpath = os.path.join(wv_norm, dfile)
            if tr_m is not None and os.path.exists(fpath):
                try:
                    from obspy import read as _oread
                    hdr = _oread(fpath, headonly=True)[0].stats
                    if (abs(float(hdr.starttime)
                            - float(tr_m.stats.starttime)) > 0.5
                            or int(hdr.npts) != int(tr_m.stats.npts)):
                        rows_to_copy.append(row)   # stale — re-export
                except Exception as e:
                    _dbg(1, f"analysis.project._export_traces stale-check "
                            f"swallowed: {e}")
            continue
        rows_to_copy.append(row)

    if not rows_to_copy:
        return  # all rows already local

    copied = 0
    for row in rows_to_copy:
        sta  = str(row.get('sta',  '') or '').strip()
        chan, r_loc = _scl(str(row.get('chan', '') or '').strip())
        wfid = row.get('wfid', -1)
        row_t0 = round(float(row.get('time', 0)), 1)

        # Look up from in-memory traces first (preserves trims/cuts)
        tr = _take(_mem_traces.get((sta, chan, row_t0), []), r_loc)
        if tr is None:
            # Fallback: try all in-memory traces for this (sta, chan)
            for k, v in list(_mem_traces.items()):
                if k[0] == sta and k[1] == chan and v:
                    tr = _take(v, r_loc)
                    if tr is not None:
                        break
        if tr is not None and tr.stats.npts > 0 and len(tr.data) == 0:
            # Header-only (SAC/MiniSEED read lazily, never drawn — e.g.
            # hidden before display): read the samples from disk below
            tr = None

        if tr is None:
            # Last resort: read from source file on disk
            dir_  = str(row.get('dir',   '') or '').strip()
            dfile = str(row.get('dfile', '') or '').strip()
            src_path = os.path.join(dir_, dfile) if dir_ not in ('-', '') else ''
            if src_path and os.path.exists(src_path):
                try:
                    from obspy import read as obspy_read
                    st = obspy_read(src_path)
                    matching = [t for t in st
                                if t.stats.station.strip() == sta
                                and t.stats.channel.strip() == chan]
                    if r_loc:
                        loc_match = [t for t in matching
                                     if (t.stats.location or '').strip() == r_loc]
                        matching = loc_match or matching
                    if matching:
                        tr = matching[0]
                except Exception:
                    pass
            if tr is None:
                from ..datasources.wfdisc_source import _read_binary
                dt = str(row.get('datatype', '') or '').strip().lower()
                if src_path and os.path.exists(src_path):
                    tr = _read_binary(row, src_path, dt)

        if tr is None:
            print(f"  _export_traces: no trace for {sta}.{chan} in memory or on disk")
            continue

        # Filename MUST carry the full identity: CSS wfdisc rows have no
        # net or loc columns, so IU.TEIG.00.BHZ vs IU.TEIG.10.BHZ (locs)
        # and IU.TEIG.BHZ vs Z7.TEIG.BHZ (Iceland — same sta name!) are
        # identical as (sta, chan, time) — a blind name made the second
        # export overwrite the first (silent data loss on restore).
        # Format NET.STA.CHANLOC.YYJJJHHMMSS.sac stays within the 32-char
        # CSS dfile field (2+1+6+1+5+1+11+4 = 31 worst case).
        t0_str = tr.stats.starttime.strftime('%y%j%H%M%S')
        _net = (tr.stats.network or '').strip()
        _loc = (tr.stats.location or '').strip()
        _chanloc = f"{tr.stats.channel.strip()}{_loc}"
        _parts = [p for p in (_net, sta, _chanloc) if p]
        fname  = f"{'.'.join(_parts)}.{t0_str}.sac"
        if len(fname) > 32:   # exotic long sta/chan — drop separators
            fname = f"{''.join(_parts)}.{t0_str}.sac"
        fpath  = os.path.join(waveforms_dir, fname)
        try:
            tr.write(fpath, format='SAC')
            proj.db.update_wfdisc(int(wfid), {
                'dir':      '.',   # relative to project.wfdisc (in waveforms/)
                'dfile':    fname,
                'datatype': 'sac',
                'foff':     632,
            })
            copied += 1
        except Exception as exc:
            print(f"  _export_traces: could not write {fpath}: {exc}")

    if copied:
        print(f"  _export_traces: wrote {copied} SAC file(s) → {waveforms_dir}")


def _write_project_asdf(proj: Project):
    """
    Write all loaded traces into a single project.h5 ASDF file inside
    <project>/waveforms/.  Updates session.loaded_files to point at it.
    """
    from .. import state as _st

    unique = _saved_traces()   # hidden traces stay in the project
    if not unique:
        return

    waveforms_dir = os.path.join(proj.path, 'waveforms')
    os.makedirs(waveforms_dir, exist_ok=True)
    asdf_path = os.path.join(waveforms_dir, 'project.h5')

    try:
        import pyasdf

        ds = pyasdf.ASDFDataSet(asdf_path, mode='w', compression="gzip-3")
        try:
            for tr in unique:
                if (tr.stats.npts > 0 and len(tr.data) == 0
                        and getattr(tr, '_file_path', None)):
                    # Header-only trace never drawn (e.g. hidden) — read samples
                    from obspy import read as _oread
                    _full = _oread(tr._file_path).select(
                        station=tr.stats.station, channel=tr.stats.channel)
                    if _full:
                        tr = _full[0]
                ds.add_waveforms(tr, tag="raw_recording")

            # Add inventory if available
            inv = _st._inventory[0]
            if inv is not None:
                ds.add_stationxml(inv)

            # Add event info as QuakeML if origin exists
            ev_lat  = _st.state.get("event_lat")
            ev_lon  = _st.state.get("event_lon")
            ev_time = _st.state.get("event_time")
            if ev_lat is not None and ev_lon is not None and ev_time is not None:
                try:
                    from obspy.core.event import Event, Origin, Catalog
                    from obspy import UTCDateTime as _UTC
                    origin = Origin(
                        latitude=float(ev_lat),
                        longitude=float(ev_lon),
                        depth=float(_st.state.get("event_depth", 0.0)) * 1000.0,
                        time=_UTC(float(ev_time)),
                    )
                    event = Event(origins=[origin])
                    event.preferred_origin_id = origin.resource_id
                    cat = Catalog(events=[event])
                    ds.add_quakeml(cat)
                except Exception as e:
                    print(f"  _write_project_asdf: QuakeML: {e}")
        finally:
            del ds

        # Redirect loaded_files to the ASDF file
        proj.session.loaded_files = [asdf_path]
        _st._loaded_source_files[:] = [asdf_path]
        print(f"  _write_project_asdf: {len(unique)} trace(s) → {asdf_path}")

    except Exception as exc:
        print(f"  _write_project_asdf failed: {exc}")


def _relink_wftags(db, synth, wfids, old_tags):
    """Rewrite wftag 'orid' rows (which origin each waveform was cut for)
    against the wfids the wfdisc rebuild just assigned.

    Links come from recorded provenance only: the trace's previous wftag
    rows (via its old wfid) and the session origin the bulletin/FDSN
    importer stamped on it (tr._orid).  Traces with neither — projects
    saved before links were kept — are backfilled: one origin inside the
    window → that origin; several → the one whose offset from the window
    start matches the offset every linked/single-origin trace shares
    (the download's pre-event time, e.g. 180 s), within 2 s.  Anything
    still ambiguous stays unlinked (time-span matching then applies)."""
    from collections import Counter
    try:
        o_times = {int(o['orid']): float(o['time']) for o in db.get_origins()
                   if o.get('orid') is not None and o.get('time') is not None}
    except Exception:
        o_times = {}
    links, pending = {}, []      # wfid → set(orid); traces to backfill
    offsets = Counter()
    for r, wfid in zip(synth, wfids):
        if not wfid or int(wfid) <= 0:
            continue
        wfid = int(wfid)
        for tr in r.get('_traces', ()):
            orids = set(old_tags.get(int(getattr(tr, '_wfid', 0) or 0), ()))
            _o = getattr(tr, '_orid', None)
            if _o is not None:
                orids.add(int(_o))
            orids &= set(o_times)            # drop links to deleted origins
            tr._wfid = wfid
            t0, t1 = float(tr.stats.starttime), float(tr.stats.endtime)
            if not orids:
                inside = [o for o, t in o_times.items() if t0 <= t <= t1]
                if len(inside) == 1:
                    orids = set(inside)
                elif inside:
                    pending.append((wfid, t0, inside))
            for o in orids:
                offsets[round(o_times[o] - t0)] += 1
            if orids:
                links.setdefault(wfid, set()).update(orids)
    n_back = 0
    if pending and offsets:
        off, _n = offsets.most_common(1)[0]
        for wfid, t0, inside in pending:
            hit = [o for o in inside if abs(o_times[o] - t0 - off) <= 2.0]
            if len(hit) == 1:
                links.setdefault(wfid, set()).add(hit[0])
                n_back += 1
    pairs = sorted((o, w) for w, os_ in links.items() for o in os_)
    try:
        db.clear_wftags('orid')
        db.add_wftags('orid', pairs)
        print(f"  _write_project_wfdisc: {len(pairs)} wftag orid link(s)"
              + (f" ({n_back} of {len(pending)} multi-origin window(s) "
                 f"resolved by the {offsets.most_common(1)[0][0]} s pre-event offset)"
                 if pending else ""))
    except Exception as e:
        print(f"  _write_project_wfdisc: wftag relink failed: {e}")
    try:
        from ..picks import invalidate_assoc_map
        invalidate_assoc_map()
    except Exception:
        pass


def _write_project_wfdisc(proj: Project):
    """
    1. Copy any externally-referenced traces into <project>/waveforms/ as
       individual SAC files (one per wfdisc row) and update the DB rows.
    2. Write the flat wfdisc catalog.
    3. Redirect session.loaded_files to that catalog.

    Because each wfdisc row now has its own dedicated SAC file, deleting a row
    in the Metadata dialog permanently removes that trace from the project —
    there is no multi-trace container that would re-introduce it on restore.
    """
    if proj.db is None:
        return

    # ── Step 0: rebuild wfdisc from unique_traces ──────────────────────────────
    # Delete all existing rows and re-register from scratch.  This avoids
    # incremental matching issues (time precision, multi-epoch duplicates)
    # and ensures the wfdisc always reflects exactly what is in memory.
    try:
        from ..trace_io import _traces_to_wfdisc_rows
        from obspy import Stream as _Stream
        unique = _saved_traces()   # hidden traces stay in the project
        if unique:
            # Lane → origin provenance (wftag 'orid') keyed by the OLD wfids,
            # read before the purge so it survives the wfid renumbering
            _old_tags = {}
            try:
                for _w in proj.db.get_wftags('orid'):
                    _old_tags.setdefault(int(_w['wfid']), set()).add(int(_w['tagid']))
            except Exception as e:
                _dbg(1, f"analysis.project._write_project_wfdisc wftag read: {e}")
            # Purge ALL existing wfdisc rows
            existing_rows = proj.db.get_wfdisc_rows()
            for row in existing_rows:
                try:
                    proj.db.delete_wfdisc(int(row['wfid']))
                except Exception as e:
                    _dbg(1, f"analysis.project._write_project_wfdisc swallowed: {e}")

            # Re-register every loaded trace
            synth = _traces_to_wfdisc_rows(_Stream(unique))
            if synth:
                # Build per-(sta,chan,time) file path map from tr._file_path.
                # Values are LISTS of (loc, fp) consumed row-by-row: wfdisc
                # rows have no loc column, so two locs of the same sta/chan
                # downloaded for the same window share a key — a scalar map
                # pointed both rows at one loc's source file.  Rows whose
                # chan carries a packed loc ('BHZ00') take the loc-matching
                # entry.
                from ..datasources.wfdisc_source import split_chan_loc as _scl0
                _sta_fp_map = {}
                for tr in unique:
                    fp = getattr(tr, '_file_path', None)
                    if fp:
                        _k = (tr.stats.station, tr.stats.channel,
                              round(float(tr.stats.starttime), 1))
                        _sta_fp_map.setdefault(_k, []).append(
                            ((tr.stats.location or '').strip(), fp))

                for r in synth:
                    sta  = r.get('sta', '')
                    chan, r_loc = _scl0(r.get('chan', ''))
                    t0_r = round(float(r.get('time', 0)), 1)
                    _fpl = _sta_fp_map.get((sta, chan, t0_r))
                    fp = None
                    if _fpl:
                        _idx = 0
                        if r_loc:
                            for _i, (_l, _) in enumerate(_fpl):
                                if _l == r_loc:
                                    _idx = _i
                                    break
                        fp = _fpl.pop(_idx)[1]
                    if (fp and os.path.exists(fp)
                            and not fp.endswith('.wfdisc')):
                        r['dir']      = os.path.dirname(fp)
                        r['dfile']    = os.path.basename(fp)
                        r['datatype'] = 'sac'
                        r['foff']     = 632
                    # else: leave dir/dfile as synthesized ('-' when the
                    # trace has no source file, e.g. loaded via a wfdisc or
                    # FDSN) — _export_traces_to_waveforms writes the
                    # in-memory trace to its own SAC file in waveforms/.
                    # Never point a row at a loaded catalog file: after the
                    # first save _loaded_source_files[0] is project.wfdisc
                    # itself, which is not waveform data.
                _new_wfids = proj.db.import_wfdisc_rows(synth)
                print(f"  _write_project_wfdisc: registered {len(synth)} trace(s)")
                _relink_wftags(proj.db, synth, _new_wfids, _old_tags)
    except Exception as exc:
        print(f"  _write_project_wfdisc: trace sync failed: {exc}")

    try:
        rows = proj.db.get_wfdisc_rows()
    except Exception as exc:
        print(f"  _write_project_wfdisc: could not read wfdisc rows: {exc}")
        return

    if not rows:
        return

    waveforms_dir = os.path.join(proj.path, 'waveforms')
    wfdisc_path   = os.path.join(waveforms_dir, 'project.wfdisc')

    # Copy external traces to waveforms/ and update DB rows
    _export_traces_to_waveforms(proj, rows, waveforms_dir)

    # Re-read rows so the flat file reflects the updated dir/dfile paths
    try:
        rows = proj.db.get_wfdisc_rows()
    except Exception as exc:
        print(f"  _write_project_wfdisc: re-read failed: {exc}")
        return

    try:
        from ..datasources.wfdisc_source import write_wfdisc_from_rows
        write_wfdisc_from_rows(rows, wfdisc_path)
    except Exception as exc:
        print(f"  _write_project_wfdisc: could not write {wfdisc_path}: {exc}")
        return

    # Redirect both the session record and the live runtime list
    proj.session.loaded_files = [wfdisc_path]
    try:
        from .. import state as _st
        _st._loaded_source_files[:] = [wfdisc_path]
    except Exception as e:
        _dbg(1, f"analysis.project._write_project_wfdisc swallowed: {e}")

    print(f"  _write_project_wfdisc: {len(rows)} row(s) → {wfdisc_path}")


def _iso_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _save_json(proj: Project):
    # Portable: SQLite → the folder's own project.db (relative), and files
    # inside the project folder stored relative to it — the folder can be
    # copied or moved anywhere.
    sess = asdict(proj.session)
    root = os.path.abspath(proj.path)
    sess["loaded_files"] = [
        os.path.relpath(f, root)
        if f and os.path.isabs(f) and os.path.normpath(f).startswith(root + os.sep)
        else f
        for f in (sess.get("loaded_files") or [])]
    data = {
        "name":    proj.name,
        "author":  proj.author,
        "created": proj.created,
        "db_url":  ("sqlite:///project.db" if (proj.db_url or "").startswith("sqlite")
                    else proj.db_url),
        "session": sess,
    }
    with open(proj.json_path, "w") as f:
        json.dump(data, f, indent=2)
