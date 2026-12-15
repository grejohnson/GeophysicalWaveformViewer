# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
trace_io.py — File I/O for waveform data: load, save, and clear.

All file loading is routed through the DataSource registry so that SAC,
MiniSEED, CSS wfdisc, and XY CSV files are all handled transparently.
"""
from gwv.constants import dbg as _dbg
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtWidgets import QFileDialog, QMessageBox
from obspy import read as obspy_read, Stream

from . import state as _st
from .constants import DEFAULT_DIR
from .datasources import get_source_for, file_filter
from .dsp import build_unique_traces
from .signals import _sigs_ref

# File types where obspy read(headonly=True) works and saves time.
# All others are read in full immediately.
_HEADONLY_EXTS = frozenset(['.sac', '.s', '.mseed', '.seed', '.miniseed'])


# Metadata extensions handled by the analysis.metadata import engine —
# anything here (or sniffed as StationXML / NEIC phase CSV) is routed to
# the metadata importer instead of the waveform reader.
_METADATA_EXTS = {
    '.xml', '.stationxml', '.site', '.sitechan', '.sensor', '.instrument',
    '.origin', '.event', '.origerr', '.arrival', '.assoc', '.amplitude',
    '.netmag', '.stamag',
}


def _classify_load_files(files: list) -> tuple:
    """Split a mixed selection into (waveform_files, metadata_files).

    Extension first; content sniffs for the ambiguous cases (XML with a
    weird extension, NEIC phase CSV vs waveform CSV)."""
    from .analysis.metadata import _is_stationxml, is_neic_phases_csv
    wf, meta = [], []
    for f in files:
        ext = os.path.splitext(f)[1].lower()
        if ext in _METADATA_EXTS:
            meta.append(f)
        elif ext in ('.csv', '.txt'):
            try:
                (meta if is_neic_phases_csv(f) else wf).append(f)
            except Exception:
                wf.append(f)
        elif ext not in ('.sac', '.mseed', '.seed', '.miniseed', '.wfdisc',
                         '.w') and _is_stationxml(f):
            meta.append(f)
        else:
            wf.append(f)
    return wf, meta


def _metadata_filter_parts() -> str:
    exts = " ".join(f"*{e}" for e in sorted(_METADATA_EXTS))
    return f"Metadata files ({exts})"


def load_files():
    """
    Open a file dialog then spawn a background thread for all blocking work.
    Emits _sigs.loaded when done.  If data is already loaded or a project is
    open, asks whether to Replace or Append — matching FDSN download behavior.

    Accepts waveforms, metadata (StationXML / CSS flat files), or any mix —
    metadata is imported first so bare SAC headers pick up site coords.
    """
    win = _st.main_window[0]
    files, _ = QFileDialog.getOpenFileNames(
        win,
        "Open waveform / metadata files",
        DEFAULT_DIR,
        file_filter().replace(
            ";;All files (*.*)",
            f";;{_metadata_filter_parts()};;All files (*.*)"),
    )
    if not files:
        return

    wf_files, meta_files = _classify_load_files(files)
    if meta_files:
        print(f"  load_files: {len(wf_files)} waveform, "
              f"{len(meta_files)} metadata file(s)")

    # ── Metadata first: bare-header waveforms in the same selection then
    # find their site rows via _restore_sac_coords_from_db ────────────────
    if meta_files:
        _import_metadata_paths(meta_files)

    if not wf_files:
        return   # metadata-only load — status already set by the importer

    # ── Ask Replace vs Append if data is already loaded ──────────────────────
    load_mode = 'fresh'
    has_data  = bool(_st.state.get("unique_traces"))
    has_proj  = _st._project[0] is not None

    if has_data or has_proj:
        from PySide6.QtWidgets import QMessageBox
        msg = QMessageBox(win)
        msg.setWindowTitle("Load Files")
        msg.setText("Data is already loaded. How would you like to load the new files?")
        msg.setInformativeText(
            "Replace: clear existing waveforms and load new files.\n"
            "Append: add new files to the current session, preserving "
            "picks, origins, and filter settings."
        )
        from . import theme
        msg.setStyleSheet(
            f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
        replace_btn = msg.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
        append_btn  = msg.addButton("Append",  QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        msg.setDefaultButton(append_btn)
        msg.exec()

        clicked = msg.clickedButton()
        if clicked is replace_btn:
            load_mode = 'fresh'
        elif clicked is append_btn:
            load_mode = 'append'
        else:
            return   # Cancel — do nothing

    _st.state['load_mode']        = load_mode
    _st.state['_n_loading_files'] = len(wf_files)
    _load_files_async(wf_files)


def load_files_list(files: list, catalog_wfdisc: bool = True,
                    load_mode: str = 'fresh'):
    """
    Programmatic load of a specific list of file paths.

    load_mode controls how _finish_load behaves:
      'fresh'   — new data; reset filter, response, scroll
      'append'  — data added to existing session; preserve all display state
      'restore' — project reopen; restore saved filter/response from project

    catalog_wfdisc=False suppresses synthetic wfdisc row generation so that
    a project restore doesn't re-insert rows the user previously deleted.
    """
    if not files:
        return
    _st.state['load_mode']         = load_mode
    _st.state['_n_loading_files']  = len(files)
    _load_files_async(files, catalog_wfdisc=catalog_wfdisc)


def _load_files_async(files: list, catalog_wfdisc: bool = True):
    """Shared implementation: spin a thread to load *files* and emit loaded."""
    # Record the original source files before anything gets consumed/cleared.
    # _sac_file_map is popped by ensure_cached so it can't be used for this.
    if _st.state.get('load_mode') == 'append':
        _st._loaded_source_files.extend(files)
    else:
        _st._loaded_source_files[:] = list(files)

    n_files = len(files)
    sigs = _sigs_ref()
    if sigs:
        sigs.status.emit(f"Reading {n_files} file(s)…")

    def _do_load():
        try:
            st      = Stream()
            st_lock = threading.Lock()
            completed = [0]
            # Collect wfdisc dirs/files for companion metadata import
            wfdisc_dirs  = []
            wfdisc_files = []
            _catalog = catalog_wfdisc   # capture for use in nested scope

            def _read_one(f):
                try:
                    source = get_source_for(f)
                    ext    = os.path.splitext(f)[1].lower()
                    if source is None:
                        # Unknown type — try generic obspy read
                        traces = obspy_read(f, headonly=True).traces
                    elif ext in _HEADONLY_EXTS:
                        # Fast header-only scan; full data loaded on demand
                        traces = obspy_read(f, headonly=True).traces
                    else:
                        # wfdisc / CSV / other — source handles it fully
                        traces = source.read(f).traces

                    if ext == '.wfdisc':
                        wfdisc_dirs.append(os.path.dirname(os.path.abspath(f)))
                        wfdisc_files.append(os.path.abspath(f))

                    for tr in traces:
                        # For headonly reads (SAC/MiniSEED), _file_path lets
                        # ensure_cached do a full re-read on demand.
                        # For full reads (wfdisc/CSV), use the actual waveform
                        # file path if the source tagged it; otherwise leave
                        # _file_path unset so ensure_cached uses tr.data as-is.
                        actual = getattr(tr, '_actual_wf_path', None)
                        if ext in _HEADONLY_EXTS:
                            tr._file_path = f
                        elif actual:
                            tr._file_path = actual
                        # else: no _file_path → ensure_cached uses tr.data
                    return traces
                except Exception as exc:
                    print(f"  Load error {f}: {exc}")
                    return []

            with ThreadPoolExecutor(max_workers=min(8, n_files)) as ex:
                futs = [ex.submit(_read_one, f) for f in files]
                for fut in as_completed(futs):
                    batch = fut.result()
                    with st_lock:
                        st.extend(batch)
                    completed[0] += 1
                    if completed[0] % 5 == 0 or completed[0] == n_files:
                        s = _sigs_ref()
                        if s:
                            s.status.emit(
                                f"Reading file {completed[0]}/{n_files}…"
                            )

            # ── Channel-name validation / normalization ───────────────────────
            # Known codes with 1-2 extra trailing chars (location code glued
            # on: BHE00, BHZ10) are renamed to the canonical code. Unknown
            # codes are LOADED AS-IS (field collects often use non-standard
            # names) and reported via an informational popup in _finish_load;
            # channel-aware features fall back to heuristics (2nd char 'D' =
            # pressure/infrasound, else seismic). Only blank channels drop.
            from .constants import normalize_channel
            nonstandard_chans: set = set()
            _keep = []
            # Glued locations (BHE00 → BHE, loc 00) and code normalization —
            # one helper, also applied when ensure_cached re-reads the file
            from .datasources.wfdisc_source import canonicalize_trace_id
            for tr in st:
                _ok, _nonstd, _msg = canonicalize_trace_id(tr)
                if not _ok:
                    continue              # blank channel — unusable, drop
                if _nonstd:
                    nonstandard_chans.add(
                        f"{tr.stats.station.strip()}."
                        f"{str(tr.stats.channel).strip()}")
                if _msg:
                    print(_msg)
                _keep.append(tr)
            st.traces[:] = _keep

            # ── Extract station metadata from SAC headers (always) ────────────
            _load_summary = {}
            sac_meta = _extract_sac_metadata(st)
            if sac_meta['site'] or sac_meta['sitechan']:
                db = _st._db[0]
                try:
                    # insert_only: SAC-header rows are bootstrap defaults
                    # (refsta=sta, statype='ss') — never overwrite existing
                    # rows, which may carry analyst edits (e.g. array refsta).
                    if sac_meta['site']:
                        db.import_site(sac_meta['site'], insert_only=True)
                    if sac_meta['sitechan']:
                        db.import_sitechan(sac_meta['sitechan'],
                                           insert_only=True)
                except Exception as _e:
                    print(f"  SAC metadata import: {_e}")
                if sac_meta['site']:
                    _load_summary['site'] = len(sac_meta['site'])
                if sac_meta['sitechan']:
                    _load_summary['sitechan'] = len(sac_meta['sitechan'])

            # ── Import wfdisc rows into DB (or session cache) ─────────────────
            # For flat .wfdisc files: parse the catalog rows directly.
            # For SAC / MiniSEED (including FDSN cache): synthesise wfdisc
            # rows from the trace stats so the Metadata dialog stays in sync.
            db = _st._db[0]
            wfdisc_covered: set = set()   # (sta, chan) already covered by flat wfdisc
            _wf_groups: dict = {}         # dataset key → parsed wfdisc rows
            if wfdisc_files:
                from .datasources.wfdisc_source import _parse_wfdisc
                for wf_path in wfdisc_files:
                    try:
                        rows = _parse_wfdisc(wf_path)
                        if not rows:
                            continue
                        wf_base = os.path.dirname(wf_path)
                        _ok_rows = []
                        for r in rows:
                            # Normalize the chan field to match the (already
                            # normalized) trace names; unknown codes are kept
                            # as-is (blank chan rows are unusable — drop).
                            _raw_ch = str(r.get('chan', '') or '').strip()
                            from .datasources.wfdisc_source import split_chan_loc as _scl
                            _pb, _pl = _scl(_raw_ch)
                            # Location-packed rows (BHZ00, BDFH5) are GWV's
                            # CSS convention — keep them packed; renaming to
                            # BHZ collapsed co-located sensors into one row
                            _canon  = _raw_ch if _pl else normalize_channel(_raw_ch)
                            if _pl:
                                wfdisc_covered.add((r['sta'], _pb))   # trace chan
                            if _canon is None:
                                if not _raw_ch:
                                    continue
                                nonstandard_chans.add(
                                    f"{str(r.get('sta','')).strip()}.{_raw_ch}")
                            else:
                                r['chan'] = _canon
                            _ok_rows.append(r)
                            # Resolve relative dir entries against the wfdisc
                            # file's own location BEFORE storing in the DB.
                            # Otherwise a row with dir='.' silently re-anchors
                            # to wherever project.wfdisc is written on save,
                            # breaking every waveform path on project reopen.
                            d  = str(r.get('dir', '') or '').strip()
                            df = str(r.get('dfile', '') or '').strip()
                            if not d or d == '-':
                                d = '.'
                            if not os.path.isabs(d):
                                d = os.path.normpath(os.path.join(wf_base, d))
                            # Mirror WfDiscDataSource.read() fallback: file
                            # sitting right next to the wfdisc itself.
                            if df and not os.path.exists(os.path.join(d, df)) \
                                    and os.path.exists(os.path.join(wf_base, df)):
                                d = wf_base
                            r['dir'] = d
                            wfdisc_covered.add((r['sta'], r['chan']))
                        # each wfdisc belongs to ITS dataset (folder +
                        # prefix) — never merged with another catalog's ids
                        from .analysis.metadata import css_dataset_key
                        _wf_groups.setdefault(
                            css_dataset_key(wf_path), []).extend(_ok_rows)
                    except Exception as _e:
                        print(f"  wfdisc parse: {_e}")

            # ── Companion CSS flat files + the wfdisc rows: ONE import per
            # dataset (folder + filename prefix) so each dataset's ids are
            # remapped together, in one transaction, never across datasets.
            if wfdisc_dirs or _wf_groups:
                css_summary = _import_companion_css(
                    wfdisc_dirs, wfdisc_groups=_wf_groups, fill=_catalog)
                _apply_origin_to_state(css_summary.get('origin_rows', []))
                # Merge CSS counts on top of any SAC-extracted counts
                for k in ('site', 'sitechan', 'sensor', 'instrument',
                          'arrival', 'origin', 'unlinked', 'ambiguous',
                          'skipped', 'no_instrument'):
                    v = css_summary.get(k, 0)
                    if v:
                        _load_summary[k] = _load_summary.get(k, 0) + v
                for k in ('origin_rows', 'arrival_rows', 'import_error'):
                    if css_summary.get(k):
                        _load_summary[k] = css_summary[k]

            # SAC / MiniSEED: generate synthetic wfdisc rows from trace stats.
            # Skipped on project restore (catalog_wfdisc=False) so user
            # deletions in the Metadata dialog are not resurrected on reopen.
            if _catalog:
                synth_rows = _traces_to_wfdisc_rows(st, skip_sta_chans=wfdisc_covered)
                if synth_rows:
                    try:
                        # '_loc': location of the trace(s) the row
                        # describes — links chanid to the right co-located
                        # sitechan row even when the chan isn't packed
                        wfids = db.import_wfdisc_rows(
                            [{**{k: v for k, v in r.items() if k != '_traces'},
                              '_loc': (r['_traces'][0].stats.location
                                       if r.get('_traces') else None)}
                             for r in synth_rows])
                        # Stamp each trace with its wfdisc row id, and write
                        # wftag provenance for traces fetched for a known
                        # origin (bulletin importer sets tr._orid).
                        _tags = set()
                        for r, _wfid in zip(synth_rows, wfids):
                            for tr in r.get('_traces', ()):
                                tr._wfid = _wfid
                                _o = getattr(tr, '_orid', None)
                                if _o is not None and _wfid > 0:
                                    _tags.add((int(_o), int(_wfid)))
                        if _tags:
                            db.add_wftags('orid', sorted(_tags))
                            print(f"  wftag: {len(_tags)} orid→wfid "
                                  f"provenance row(s)")
                    except Exception as _e:
                        print(f"  wfdisc (trace) DB import: {_e}")

            # Store summary so _finish_load (GUI thread) can show the dialog
            _st.state['_load_summary'] = _load_summary

            # Restore station coords from DB for any trace lacking SAC stla/stlo
            # (e.g. MSEED cache files don't carry SAC headers)
            _restore_sac_coords_from_db(st)

            # Popup is shown by _finish_load on the GUI thread
            _st.state['_nonstandard_channels'] = sorted(nonstandard_chans)

            unique = build_unique_traces(st)
            s = _sigs_ref()
            if s:
                s.loaded.emit(unique)

        except Exception as e:
            s = _sigs_ref()
            if s:
                s.err.emit(f"Load error: {e}")

    threading.Thread(target=_do_load, daemon=True).start()


def _traces_to_wfdisc_rows(stream, skip_sta_chans: set = None) -> list[dict]:
    """
    Build synthetic wfdisc row dicts from ObsPy trace stats.

    Used for SAC and MiniSEED loads (FDSN cache, direct file open) so the
    CSS Metadata → Wfdisc tab stays populated without a separate wfdisc file.
    One row is generated per unique (sta, chan, starttime) — multiple epochs
    of the same station/channel are preserved.

    Parameters
    ----------
    stream          : ObsPy Stream
    skip_sta_chans  : set of (sta, chan, rounded_time) already in the DB.
                      For backward compat, (sta, chan) tuples are also accepted
                      and will match any epoch of that station/channel.
    """
    from datetime import datetime as _dt
    from collections import defaultdict
    skip = skip_sta_chans or set()
    seen: set = set()
    rows: list[dict] = []
    _row_by_key: dict = {}   # key → row, so dup traces share the row's wfid

    # Conflict scan: CSS wfdisc has no location-code column, so when the
    # same sta/chan appears with more than one loc (e.g. IU.TEIG.00.BHZ
    # and IU.TEIG.10.BHZ) the rows would be indistinguishable — and worse,
    # collapse to one when start times match.  For those conflicts only,
    # pack the loc into the 8-char chan field: 'BHZ' + '00' → 'BHZ00'
    # (split back on read by wfdisc_source.split_chan_loc).
    _locs_by_sc = defaultdict(set)
    for tr in stream:
        _locs_by_sc[(tr.stats.station.strip(), tr.stats.channel.strip())].add(
            (tr.stats.location or '').strip())

    for tr in stream:
        sta  = tr.stats.station.strip()
        chan = tr.stats.channel.strip()
        loc  = (tr.stats.location or '').strip()
        if loc and len(_locs_by_sc[(sta, chan)]) > 1:
            from .datasources.wfdisc_source import pack_chan_loc
            chan = pack_chan_loc(chan, loc)
        t0_r = round(float(tr.stats.starttime), 1)
        key  = (sta, chan, t0_r)
        # Check both 3-tuple (sta, chan, time) and legacy 2-tuple (sta, chan)
        if key in skip or (sta, chan) in skip:
            continue
        if key in seen:
            # Duplicate trace of an existing row — share its future wfid
            _row = _row_by_key.get(key)
            if _row is not None:
                _row['_traces'].append(tr)
            continue
        seen.add(key)

        t0   = float(tr.stats.starttime)
        t1   = float(tr.stats.endtime)
        ns   = tr.stats.npts
        sr   = tr.stats.sampling_rate
        jd   = int(tr.stats.starttime.strftime('%Y%j'))

        # Prefer the actual file path; fall back to empty strings
        fp   = getattr(tr, '_file_path', None) or ''
        ext  = os.path.splitext(fp)[1].lower() if fp else ''
        dt   = 'sac' if ext == '.sac' else ('ms' if ext in ('.mseed', '.seed', '.miniseed') else '-')
        fdir = os.path.dirname(os.path.abspath(fp)) if fp else '-'
        fname = os.path.basename(fp) if fp else '-'
        foff = 0

        # SAC data header is 632 bytes; wfdisc foff conventionally points past it
        if ext == '.sac':
            foff = 632

        # calib from SAC header if present
        calib = 1.0
        sac = getattr(tr.stats, 'sac', None)
        if sac:
            c = sac.get('scale', None) or sac.get('calib', None)
            if c and float(c) not in (0.0, -12345.0):
                calib = float(c)

        rows.append({
            'sta':      sta,
            'chan':     chan,
            'time':     t0,
            'wfid':     -1,        # let DB assign
            'chanid':   -1,
            'jdate':    jd,
            'endtime':  t1,
            'nsamp':    ns,
            'samprate': sr,
            'calib':    calib,
            'calper':   -1.0,
            'instype':  '-',
            'segtype':  'o',
            'datatype': dt,
            'clip':     'n',
            'dir':      fdir,
            'dfile':    fname,
            'foff':     foff,
            'commid':   -1,
            'lddate':   _dt.utcnow(),
            '_traces':  [tr],   # popped by caller before DB insert
        })
        _row_by_key[key] = rows[-1]

    return rows


def _import_companion_css(dirs: list, wfdisc_groups: dict = None,
                          fill: bool = True) -> dict:
    """
    Scan for CSS companion files alongside loaded wfdisc file(s) — EVERY
    CSS table (station tables, origin, event, arrival, assoc, origerr,
    netmag, amplitude, stamag) — and import them together with the wfdisc
    rows, ONE import per dataset (folder + filename prefix,
    metadata.css_dataset_key).  Always runs — no project required.

    *wfdisc_groups*: {dataset key: [wfdisc rows]} from the load path.

    Returns a summary dict:
      {
        <table>: n, ...,  'unlinked' / 'ambiguous' / 'skipped' /
        'no_instrument' / 'import_error' when relevant,
        'origin_rows': [dict, ...],   # for state population
        'arrival_rows': [dict, ...],  # for session pick rendering
      }
    """
    from .analysis.metadata import (
        _CSS_STATION_PARSERS, css_dataset_key, css_table_for_ext,
        import_css_datasets)

    db      = _st._db[0]
    groups: dict = {}
    seen = set()
    for d in set(dirs):
        try:
            for fname in sorted(os.listdir(d)):
                t = css_table_for_ext(fname)
                if t is None:
                    continue
                fpath = os.path.join(d, fname)
                if fpath in seen:
                    continue
                seen.add(fpath)
                try:
                    rows = _CSS_STATION_PARSERS[t](fpath)
                    groups.setdefault(css_dataset_key(fpath), {}) \
                          .setdefault(t, []).extend(rows)
                    print(f"  Parsed {len(rows)} {t} rows: {fname}")
                except Exception as exc:
                    print(f"  Parse skip {fname}: {exc}")
        except Exception as exc:
            print(f"  Companion scan failed for {d}: {exc}")
    for key, rows in (wfdisc_groups or {}).items():
        if rows:
            groups.setdefault(key, {}).setdefault('wfdisc', []).extend(rows)

    # Only the datasets whose wfdisc was actually LOADED bring their event
    # tables (origin, event, arrival, assoc, origerr, magnitudes).  Other
    # datasets in the same folder contribute station tables only (site,
    # sitechan, sensor, instrument — e.g. a shared net.site next to
    # ev1.wfdisc); their events are left for Import Metadata.
    _loaded = set(wfdisc_groups or ())
    _station = ('site', 'sitechan', 'sensor', 'instrument')
    for key in list(groups):
        if key in _loaded:
            continue
        _ev = sorted(t for t in groups[key] if t not in _station)
        if _ev:
            print(f"  not imported: {os.path.join(*key)}.{{{','.join(_ev)}}} "
                  f"— no wfdisc of that dataset was loaded; use Data → "
                  f"Import Metadata to add it")
        groups[key] = {t: r for t, r in groups[key].items() if t in _station}
        if not groups[key]:
            del groups[key]

    summary = import_css_datasets(groups, db, fill=fill) if groups else {}
    summary.pop('wfids', None)

    # New sensor/instrument rows may carry CSS response files — merge them
    # into the session inventory so response removal works without StationXML.
    if summary.get('sensor') or summary.get('instrument'):
        try:
            from .analysis.css_response import merge_css_responses
            n = merge_css_responses(db)
            if n:
                print(f"  CSS responses: merged {n} channel response(s) "
                      "into session inventory")
        except Exception as exc:
            print(f"  CSS response merge failed: {exc}")

    summary['origin_rows']  = [r for g in groups.values()
                               for r in g.get('origin', ())]
    summary['arrival_rows'] = [r for g in groups.values()
                               for r in g.get('arrival', ())]
    return summary


def _extract_sac_metadata(stream) -> dict:
    """
    Build CSS site and sitechan rows from SAC header fields in *stream*.

    site row    — created when STLA/STLO are present (≠ -12345).
                  One row per unique station name; elevation from STEL (m→km).
    sitechan row — created for each unique (sta, chan) whose station has valid
                  coordinates; CMPAZ→hang, CMPINC→vang (degrees).
                  hang = -1 (unknown) when CMPAZ is absent — never a made-up
                  0°, which turns E/2 channels north; vang 0 (Z) / 90 default.

    Returns {'site': [dict,...], 'sitechan': [dict,...]}.
    """
    from datetime import datetime as _dt

    _NULL      = -12345.0
    _lddate    = _dt.utcnow()   # Pisces lddate is DateTime; must be datetime, not float
    site_seen  = {}   # sta       → row dict
    chan_seen  = {}   # (sta,chan) → row dict

    # Co-located sensors (same sta/chan at several locations) each get a
    # sitechan row under the loc-packed chan (BHZ00/BHZ10): their
    # orientation / depth can differ.  Single-location channels stay plain.
    from .datasources.wfdisc_source import pack_chan_loc
    _locs = {}
    for tr in stream:
        _locs.setdefault((tr.stats.station.strip(), tr.stats.channel.strip()),
                         set()).add((tr.stats.location or '').strip())

    for tr in stream:
        sac = getattr(tr.stats, 'sac', None)
        if not sac:
            continue

        sta  = tr.stats.station.strip()
        chan = tr.stats.channel.strip()
        if not sta:
            continue
        if len(_locs.get((sta, chan), ())) > 1:
            chan = pack_chan_loc(chan, tr.stats.location)

        stla = float(sac.get('stla', _NULL))
        stlo = float(sac.get('stlo', _NULL))
        if stla == _NULL or stlo == _NULL:
            continue   # no usable coordinates → skip

        ondate = int(_dt.utcfromtimestamp(
            float(tr.stats.starttime)).strftime('%Y%j'))

        # ── site ──────────────────────────────────────────────────────────────
        if sta not in site_seen:
            stel = float(sac.get('stel', 0.0))
            if stel == _NULL:
                stel = 0.0
            site_seen[sta] = {
                'sta':     sta,
                'ondate':  ondate,
                'offdate': -1,
                'lat':     round(stla, 6),
                'lon':     round(stlo, 6),
                'elev':    round(stel / 1000.0, 4),   # m → km
                'staname': sta,
                'statype': 'ss',
                'refsta':  sta,
                'dnorth':  0.0,
                'deast':   0.0,
                'lddate':  _lddate,
            }

        # ── sitechan ──────────────────────────────────────────────────────────
        key = (sta, chan)
        if chan and key not in chan_seen:
            cmpaz  = float(sac.get('cmpaz',  _NULL))
            cmpinc = float(sac.get('cmpinc', _NULL))
            hang   = round(cmpaz,  2) if cmpaz  != _NULL else -1.0
            vang   = round(cmpinc, 2) if cmpinc != _NULL else (0.0 if tr.stats.channel.strip()[-1:] == 'Z' else 90.0)
            stdp   = float(sac.get('stdp', 0.0))
            if stdp == _NULL:
                stdp = 0.0
            chan_seen[key] = {
                'sta':     sta,
                'chan':    chan,
                'ondate':  ondate,
                'offdate': -1,
                'ctype':   'n',
                'edepth':  round(stdp / 1000.0, 4),   # m → km
                'hang':    hang,
                'vang':    vang,
                'descrip': '-',
                'lddate':  _lddate,
            }

    site_rows = list(site_seen.values())
    chan_rows  = list(chan_seen.values())
    if site_rows:
        print(f"  SAC headers: {len(site_rows)} site, {len(chan_rows)} sitechan rows extracted")
    return {'site': site_rows, 'sitechan': chan_rows}


def _maybe_add_origin_to_db(upsert: bool = False):
    """
    Write an origin row to the DB from the current event state.

    upsert=False (default, used by auto-sources such as SAC/FDSN load):
        Skip if a matching origin (same time within 30 s) already exists.

    upsert=True (used by Set Event dialog):
        Update the closest existing origin if one exists within 30 s;
        otherwise insert a new row.  This lets the user refine the event
        parameters without accumulating duplicates.

    Safe to call from any thread — each call opens its own SQLAlchemy Session.
    No-op when no project DB is open or lat/lon/time are incomplete.
    """
    db = _st._db[0]
    if db is None:
        return
    lat = _st.state.get("event_lat")
    lon = _st.state.get("event_lon")
    t   = _st.state.get("event_time")
    if lat is None or lon is None or t is None:
        return
    t_ep  = float(t)
    lat_f = float(lat)
    lon_f = float(lon)
    try:
        existing = db.get_origins()
        match = next(
            (r for r in existing if abs((r.get('time') or 0) - t_ep) < 30.0),
            None,
        )
        depth_f = float(_st.state.get("event_depth") or 0.0)
        from .actions import set_event_quiet
        if match:
            _orid = int(match['orid'])
            if upsert:
                db.update_origin(_orid,
                                 lat=lat_f, lon=lon_f, time=t_ep,
                                 depth=depth_f)
            set_event_quiet(orid=_orid)
        else:
            _orid = db.add_origin(lat=lat_f, lon=lon_f,
                                  depth=depth_f, time_epoch=t_ep,
                                  auth='GWV')
            set_event_quiet(orid=_orid)
    except Exception as _e:
        print(f"  Auto origin write failed: {_e}")


def _restore_sac_coords_from_db(stream):
    """
    For any trace in *stream* that lacks SAC stla/stlo, look up the station
    in the open project DB and stamp coordinates back onto tr.stats.sac.
    Safe to call from background threads — only reads from DB.
    """
    db = _st._db[0]
    if db is None:
        return
    for tr in stream:
        sac = getattr(tr.stats, 'sac', None) or {}
        if sac.get('stla', -12345) == -12345 or 'stla' not in sac:
            # Use the trace's own epoch so ondate/offdate selects the right row
            epoch = float(tr.stats.starttime)
            try:
                row = db.get_site(tr.stats.station, epoch)
            except Exception:
                continue
            if row:
                if not hasattr(tr.stats, 'sac') or tr.stats.sac is None:
                    tr.stats.sac = {}
                tr.stats.sac['stla'] = float(row['lat'])
                tr.stats.sac['stlo'] = float(row['lon'])
                tr.stats.sac['stel'] = float(row.get('elev', 0.0)) * 1000.0  # km→m


def _apply_origin_to_state(origin_rows: list = None):
    """
    Populate state["event_lat/lon/time"] from the best available origin.
    Priority: SAC headers (already set) > supplied rows > DB > session cache.
    Called from load thread; only writes plain Python values to state dict.
    """
    if _st.state.get("event_lat") is not None:
        return   # already set from SAC headers or previous call

    # Build candidate list
    candidates = list(origin_rows or [])
    if not candidates:
        try:
            candidates = _st._db[0].get_origins()
        except Exception as e:
            _dbg(1, f"trace_io._apply_origin_to_state swallowed: {e}")

    if not candidates:
        return

    o   = candidates[0]
    lat = o.get('lat')
    lon = o.get('lon')
    t   = o.get('time')
    if lat is None or lat == -999.0 or lon is None or lon == -999.0:
        return

    from .actions import set_event_quiet
    _dep = o.get('depth')
    set_event_quiet(lat=float(lat), lon=float(lon),
                    depth=(float(_dep) if _dep is not None and _dep != -999.0
                           else 0.0))
    if t:
        set_event_quiet(time=float(t))
    mag_keys = [k for k in ('mb', 'ms', 'ml') if (o.get(k) or -999) > 0]
    mag_str  = f"M{o[mag_keys[0]]:.1f}" if mag_keys else ""
    set_event_quiet(label=mag_str)


def _check_metadata_on_load():
    """
    Called after data is displayed.  If metadata is missing,
    show a one-shot informational popup (non-blocking).
    """
    if not _st.has_min_metadata():
        win = _st.main_window[0]
        QMessageBox.information(
            win,
            "No station metadata detected",
            "No station coordinates or channel info found in the database.\n\n"
            "Some features (picks saved to DB, FK analysis, project save) "
            "require metadata.\n\n"
            "Use  Data → Import Metadata  to load a CSS site/sitechan file "
            "or StationXML.",
        )


def save_sac_files():
    """Save all currently loaded traces to SAC files in a chosen directory."""
    from .plot.canvas import set_status
    if not _st.state["unique_traces"]:
        set_status("No data loaded to save.")
        return
    win = _st.main_window[0]
    directory = QFileDialog.getExistingDirectory(
        win, "Select output directory for SAC files", ""
    )
    if not directory:
        return

    from obspy.geodetics import gps2dist_azimuth
    ev_lat   = _st.state.get("event_lat")
    ev_lon   = _st.state.get("event_lon")
    ev_time  = _st.state.get("event_time")
    ev_label = _st.state.get("event_label", "")

    saved = failed = 0
    for tr in _st.state["unique_traces"]:
        try:
            tc = tr.copy()
            if not hasattr(tc.stats, "sac") or tc.stats.sac is None:
                tc.stats.sac = {}

            if ev_lat is not None:
                tc.stats.sac["evla"] = float(ev_lat)
            if ev_lon is not None:
                tc.stats.sac["evlo"] = float(ev_lon)
            if ev_label:
                tc.stats.sac["kevnm"] = ev_label[:16]
            if ev_time is not None:
                from .datasources.sac import sac_origin_offset
                tc.stats.sac["o"] = sac_origin_offset(tc, ev_time)

            if ev_lat is not None and ev_lon is not None:
                try:
                    stla = float(tc.stats.sac.get("stla", float("nan")))
                    stlo = float(tc.stats.sac.get("stlo", float("nan")))
                    if stla == stla and stlo == stlo:   # NaN check
                        dist_m, az, baz = gps2dist_azimuth(
                            ev_lat, ev_lon, stla, stlo
                        )
                        dist_km = dist_m / 1000.0
                        gcarc   = dist_km / 111.195
                        tc.stats.sac["dist"]  = dist_km
                        tc.stats.sac["az"]    = az
                        tc.stats.sac["baz"]   = baz
                        tc.stats.sac["gcarc"] = gcarc
                except (KeyError, TypeError, ValueError) as e:
                    _dbg(1, f"trace_io.save_sac_files swallowed: {e}")

            start_s = tc.stats.starttime.strftime("%Y%m%dT%H%M%S")
            fname   = (f"{tc.stats.network}.{tc.stats.station}."
                       f"{tc.stats.location}.{tc.stats.channel}__{start_s}.sac")
            tc.write(os.path.join(directory, fname), format="SAC")
            saved += 1
        except Exception as e:
            print(f"  Save failed for {tr.id}: {e}")
            failed += 1

    msg = f"Saved {saved} SAC file(s) to {os.path.basename(directory)}"
    if failed:
        msg += f"  ({failed} failed — see console)"
    set_status(msg)


def save_wfdisc_files():
    """
    Write a CSS wfdisc catalog file (datatype='sac') pointing to SAC files
    written alongside it.  Both files land in the user-chosen directory.
    """
    from .plot.canvas import set_status
    if not _st.state["unique_traces"]:
        set_status("No data loaded to save.")
        return

    win = _st.main_window[0]
    directory = QFileDialog.getExistingDirectory(
        win, "Select output directory for wfdisc + SAC files", ""
    )
    if not directory:
        return

    from .datasources.wfdisc_source import write_wfdisc
    stream = Stream(_st.state["unique_traces"])
    wfdisc_path = os.path.join(directory, "output.wfdisc")
    try:
        write_wfdisc(stream, directory, wfdisc_path, datatype="sac")
        n = len(stream)
        set_status(
            f"Wrote {n} trace(s): "
            f"{os.path.basename(wfdisc_path)} + SAC files in "
            f"{os.path.basename(directory)}"
        )
    except Exception as exc:
        set_status(f"wfdisc export failed: {exc}")


def save_asdf_file():
    """Export all currently loaded traces to an ASDF (HDF5) file."""
    from .plot.canvas import set_status
    if not _st.state["unique_traces"]:
        set_status("No data loaded to save.")
        return
    win = _st.main_window[0]
    path, _ = QFileDialog.getSaveFileName(
        win, "Export ASDF file", "",
        "ASDF files (*.h5 *.asdf);;All files (*.*)",
    )
    if not path:
        return

    try:
        import pyasdf

        ds = pyasdf.ASDFDataSet(path, mode='w', compression="gzip-3")
        try:
            # Add waveforms
            for tr in _st.state["unique_traces"]:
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
                        depth=float(_st.state.get("event_depth", 0.0)) * 1000.0,  # km→m
                        time=_UTC(float(ev_time)),
                    )
                    event = Event(origins=[origin])
                    event.preferred_origin_id = origin.resource_id
                    ev_label = _st.state.get("event_label", "")
                    if ev_label:
                        event.event_descriptions = []
                    cat = Catalog(events=[event])
                    ds.add_quakeml(cat)
                except Exception as e:
                    print(f"  save_asdf: QuakeML write: {e}")
        finally:
            del ds

        n = len(_st.state["unique_traces"])
        set_status(f"Exported {n} trace(s) to {os.path.basename(path)}")

    except Exception as exc:
        set_status(f"ASDF export failed: {exc}")
        print(f"  save_asdf_file error: {exc}")


# CSS extensions the metadata importer can parse, in import order
# (instrument before sensor for inid refs, site before sitechan,
# origin/event before origerr, arrivals before assoc, amplitude
# before stamag for ampid refs, netmag before stamag for magid refs).
_CSS_IMPORT_ORDER = ('.instrument', '.sensor', '.site', '.sitechan',
                     '.origin', '.event', '.origerr', '.arrival',
                     '.assoc', '.amplitude', '.netmag', '.stamag')
# Prefix siblings we recognize but cannot import here
_CSS_SKIP_NOTE = {
    '.wfdisc':  "waveforms — use 📂 Load Files",
    '.lastid':  "id counters — not imported",
    '.remark':  "comments — not imported",
}


def _css_family_dialog(parent, prefix, dirname, filenames):
    """Checklist of prefix-named CSS siblings.  Importable files are
    checked by default; unsupported ones are shown disabled with a note.
    Returns selected paths in import order, or None if cancelled."""
    from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout,
                                   QCheckBox, QPushButton, QLabel)
    from . import theme

    dlg = QDialog(parent)
    dlg.setWindowTitle("CSS table family found")
    dlg.setStyleSheet(f"background:{theme.get('BG_PANEL')};"
                      f" color:{theme.get('FG_TEXT')};")
    lay = QVBoxLayout(dlg)
    lay.addWidget(QLabel(f"Files sharing the prefix \"{prefix}\" — "
                         "select which to import:"))

    boxes = []
    for fn in filenames:
        e = os.path.splitext(fn)[1].lower()
        if e in _CSS_IMPORT_ORDER:
            cb = QCheckBox(fn)
            cb.setChecked(True)
        else:
            note = _CSS_SKIP_NOTE.get(e, "unrecognized — not imported")
            cb = QCheckBox(f"{fn}    ({note})")
            cb.setChecked(False)
            cb.setEnabled(False)
        boxes.append((cb, fn, e))
        lay.addWidget(cb)

    br = QHBoxLayout()
    br.addStretch()
    ok_btn = QPushButton("Import Selected")
    cancel_btn = QPushButton("Cancel")
    ok_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    br.addWidget(cancel_btn)
    br.addWidget(ok_btn)
    lay.addLayout(br)
    ok_btn.setDefault(True)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    sel = [(fn, e) for cb, fn, e in boxes if cb.isChecked()]
    sel.sort(key=lambda t: _CSS_IMPORT_ORDER.index(t[1]))
    return [os.path.join(dirname, fn) for fn, _e in sel]


def _import_metadata_paths(paths: list) -> dict:
    """Import metadata files into the session DB (always present — temp
    in-memory when no project is open).  Emits the change signals so the
    metadata dialog, map, and picks refresh.  Returns per-table counts."""
    from .plot.canvas import set_status
    db = _st._db[0]
    win = _st.main_window[0]
    try:
        from .analysis.metadata import import_metadata_file as _do_import
        from .analysis.metadata import import_css_station_files
        # Station tables (+ arrivals) of the selection: ONE shared import so
        # their inid / chanid references are remapped together
        result, paths = import_css_station_files(list(paths), db)
        for p in paths:
            r = _do_import(p, db, orid=_st.state.get("orid"))
            if isinstance(r, dict):
                for k, v in r.items():
                    result[k] = result.get(k, 0) + v
        if result.get('sensor') or result.get('instrument'):
            try:
                from .analysis.css_response import merge_css_responses
                n_resp = merge_css_responses(db)
                if n_resp:
                    print(f"  CSS responses: merged {n_resp} channel "
                          "response(s) into session inventory")
            except Exception as exc:
                print(f"  CSS response merge failed: {exc}")
        # Newly imported site rows: backfill coords onto already-loaded
        # traces whose SAC headers lack stla/stlo, then refresh the map.
        if result.get('site'):
            try:
                _restore_sac_coords_from_db(_st.state.get("unique_traces", []))
            except Exception as exc:
                print(f"  coord backfill after import failed: {exc}")
        # Newly imported arrivals: draw as picks on any matching loaded
        # traces (channel-aware lane matching in load_db_picks)
        if result.get('arrival') or result.get('assoc'):
            try:
                from .picks import load_db_picks
                load_db_picks()
            except Exception as exc:
                print(f"  pick refresh after import failed: {exc}")
        from .signals import _sigs_ref
        _s = _sigs_ref()
        if _s:
            if result.get('arrival') or result.get('assoc'):
                _s.arrivals_changed.emit()
            if result.get('origin') or result.get('event'):
                _s.origin_changed.emit()
        # Link waveforms / picks / sensors to new sitechan rows — the CSS
        # dataset import already did; StationXML / other files did not
        if paths:
            try:
                db.fill_chanids()
            except Exception as exc:
                print(f"  chanid fill-in after import failed: {exc}")
        _err = result.pop('import_error', None)
        _summary = ", ".join(f"{v} {k}" for k, v in result.items()) or "0 rows"
        set_status(f"Metadata imported: {_summary}")
        if _err:
            QMessageBox.critical(
                win, "Import error",
                "These datasets failed and were rolled back (nothing from "
                "them was stored):\n\n" + _err)
        _warn = []
        if result.get('no_instrument'):
            _warn.append(f"{result['no_instrument']} sensor(s) have no "
                         "instrument (response) — import the .instrument "
                         "file together with the .sensor file.")
        if result.get('skipped'):
            _warn.append(f"{result['skipped']} row(s) skipped: they refer to "
                         "an id (arid / orid / magid …) that is not in the "
                         "imported files — select all of a dataset's files "
                         "in one import.  Details in the console.")
        if _warn:
            QMessageBox.warning(win, "Metadata import", "\n\n".join(_warn))
        return result
    except Exception as exc:
        QMessageBox.critical(win, "Import error", str(exc))
        return {}


def import_metadata_file():
    """
    Open a file dialog for metadata import (CSS site/sitechan or StationXML).
    Works with or without a project — a session temp DB always exists and
    is promoted into any project saved later.
    """
    win = _st.main_window[0]
    path, _ = QFileDialog.getOpenFileName(
        win,
        "Import metadata",
        "",
        "Metadata files (*.xml *.site *.sitechan *.sensor *.instrument"
        " *.origin *.event *.origerr *.arrival *.assoc *.amplitude"
        " *.netmag *.stamag *.csv);;"
        "StationXML (*.xml);;CSS flat files (*.site *.sitechan *.sensor"
        " *.instrument *.origin *.event *.origerr *.arrival *.assoc"
        " *.amplitude *.netmag *.stamag);;"
        "NEIC phase CSV (*.csv);;"
        "All files (*.*)",
    )
    if not path:
        return

    # CSS flat files travel as a prefix-named family (test.site,
    # test.sitechan, test.origin, ...) — offer a checklist of all siblings.
    base, ext = os.path.splitext(path)
    paths = [path]
    if ext.lower() in _CSS_IMPORT_ORDER:
        d = os.path.dirname(path) or "."
        pfx = os.path.basename(base) + "."
        sibs = sorted(f for f in os.listdir(d)
                      if f.startswith(pfx)
                      and os.path.isfile(os.path.join(d, f)))
        if len(sibs) > 1:
            sel = _css_family_dialog(win, os.path.basename(base), d, sibs)
            if sel is None:
                return          # cancelled
            if sel:
                paths = sel

    _import_metadata_paths(paths)


def clear_data():
    """
    NUCLEAR session reset — everything goes.  Equivalent to closing and
    re-opening GWV from scratch.  Closes the DB, drops the project
    reference, clears every dict/list/set/cache in state, removes all
    canvas items, hides all panels, and resets all counters.
    """
    from .plot.canvas import set_status, _show_placeholder, _update_title
    from .picks import clear_picks

    pw = _st.state.get("canvas")

    # ── Close project + DB ───────────────────────────────────────────────────
    if _st._project[0] is not None:
        try:
            from .analysis.project import close_project
            close_project(_st._project[0])
        except Exception as e:
            _dbg(1, f"trace_io.clear_data swallowed: {e}")
        _st._project[0] = None
    if _st._db[0] is not None:
        try:
            _st._db[0].close()
        except Exception as e:
            _dbg(1, f"trace_io.clear_data swallowed: {e}")
    # Always replace with a fresh in-memory DB so all features work without a project
    from .analysis.db import create_temp_db
    _st._db[0] = create_temp_db()

    # ── Waveform / cache / slot state ────────────────────────────────────────
    _st._trace_scales.clear()
    _st._manual_scales.clear()
    _st._trace_peaks.clear()
    _st._resp_peaks.clear()
    _st._raw_trace_data.clear()
    _st._sac_file_map.clear()
    _st._slot_filter.clear()
    _st._next_slot_id[0] = 1
    _st._inventory[0] = None
    _st.state["unique_traces"] = []
    _st.state["hidden_traces"] = []
    _st.state["cache"]         = {}
    _st.state["lines"]         = {}
    _st.state["offsets"]       = {}
    _st.state["pens"]          = {}
    _st.state["arrivals"]      = {}
    _st.state["separators"]    = []
    _st.state["amp_scale_items"] = {}
    _st.state["xlim_global"]   = None
    _st.state["scroll_pos"]    = 0
    _st.state["n_show"]        = 0
    _st.state["selected_traces"] = set()
    _st._sel_anchor[0] = None
    _st.state["_sel_regions"]  = {}
    _st.state["_align_mode"]   = "absolute"
    _st.state.pop("_last_tick_key", None)
    _st.state.pop("_pending_scale_waveforms", None)
    _st.state.pop("_pending_equalize_waveforms", None)
    _st.state.pop("_pending_project_restore", None)
    _st.state.pop("_nonstandard_channels", None)
    _st.state.pop("_load_summary", None)
    # Unsaved focal mechanisms / pending deletes belong to the old session —
    # focids are per project, so a stale delete must not reach the next one.
    _st.state.pop("focal_mechanisms", None)
    _st.state.pop("focal_deleted", None)
    _st.state.pop("fm_source", None)
    _st.state.pop("_fm_reference", None)
    _st.state.pop("_pol3c_params", None)
    _st._loaded_source_files.clear()
    _st._pending_xlim[0] = None
    _st._view_history.clear()

    # ── Filter / response state ───────────────────────────────────────────────
    _st.state["freqmin"]          = 0.0
    _st.state["freqmax"]          = 0.0
    _st.state["remove_response"]  = False
    _st.state["resp_output"]      = "VEL"
    _st.state["resp_stas"]        = set()
    _st.state["auto_associate"]   = False
    _st.state.pop("resp_output_display", None)
    fmin_e = _st.state.get("_fmin_entry")
    fmax_e = _st.state.get("_fmax_entry")
    if fmin_e: fmin_e.setText("0")
    if fmax_e: fmax_e.setText("0")
    combo = _st._preset_combo[0]
    if combo is not None:
        combo.blockSignals(True)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)

    # ── Event / origin state ──────────────────────────────────────────────────
    from .actions import set_event_quiet
    set_event_quiet(lat=None, lon=None, time=None, label="", depth=0.0,
                    orid=None)

    # ── Event bar ─────────────────────────────────────────────────────────────
    bar = _st._event_bar[0]
    if bar is not None:
        bar.refresh()

    # ── Canvas overlays (ref line, dual cursor, crosshair) ───────────────────
    for _ref in [_st._ref_line, _st._dual_region,
                 _st._crosshair_vline, _st._crosshair_hline,
                 _st._crosshair_label]:
        if _ref[0] is not None and pw:
            try:
                pw.removeItem(_ref[0])
            except Exception as e:
                _dbg(1, f"trace_io.clear_data swallowed: {e}")
            _ref[0] = None

    # ── Spectrogram ───────────────────────────────────────────────────────────
    _st._sgram_sta[0] = None
    if _st._sgram_region[0] is not None:
        if pw:
            try:
                pw.removeItem(_st._sgram_region[0])
            except Exception as e:
                _dbg(1, f"trace_io.clear_data swallowed: {e}")
        _st._sgram_region[0] = None
        if _st._sgram_panel[0] is not None:
            _st._sgram_panel[0].setVisible(False)

    # ── Picks ─────────────────────────────────────────────────────────────────
    clear_picks()
    _st._pick_undo_stack.clear()
    _st._pick_mode_active[0] = False

    # ── Open FK / analysis windows ───────────────────────────────────────────
    for win in list(_st._fk_windows):
        try:
            win.close()
        except Exception as e:
            _dbg(1, f"trace_io.clear_data swallowed: {e}")
    _st._fk_windows.clear()
    # Do NOT clear _fk_time_updaters wholesale: each FK/Trend window just
    # closed deregisters its own entry via its finished handler, and PSD
    # dialogs (which intentionally survive a data clear so locked curves
    # persist) keep theirs — clearing here permanently killed their
    # dual-cursor live time sync.

    # ── Custom phases ────────────────────────────────────────────────────────
    _st._custom_phases['seismic'].clear()
    _st._custom_phases['infrasound'].clear()

    # ── Canvas / UI reset ────────────────────────────────────────────────────
    if pw:
        pw.clear()
    _show_placeholder()
    _update_title()

    try:
        from .dialogs.map_dialog import update_map
        update_map()
    except Exception as e:
        _dbg(1, f"trace_io.clear_data swallowed: {e}")

    set_status("Session cleared.")

def cut_to_dual_cursor():
    """
    Trim the SELECTED trace(s) in memory to the dual-cursor time window.
    Requires a selection — cutting everything loaded by accident is too
    destructive (typical use: cut many segments out of copies of a long
    trace for pooled PSD noise analysis).
    Clears the processing cache so re-processing uses the trimmed data.
    Does NOT modify any files on disk — save afterward to persist.
    """
    from PySide6.QtWidgets import QMessageBox
    from obspy import UTCDateTime
    from .plot.canvas import set_status, redraw, slot_id
    from .signals import _sigs_ref

    if _st._dual_region[0] is None:
        set_status("Cut: no dual cursor active — press 'd' to place one.")
        return

    t0, t1 = _st._dual_region[0].getRegion()
    if t1 - t0 < 0.1:
        set_status("Cut: dual cursor window is too narrow.")
        return

    t0_utc = UTCDateTime(t0)
    t1_utc = UTCDateTime(t1)
    t0_str = str(t0_utc)[:19]
    t1_str = str(t1_utc)[:19]

    unique = _st.state.get("unique_traces", [])
    if not unique:
        set_status("Cut: no traces loaded.")
        return

    sel = _st.state.get("selected_traces") or set()
    traces = [tr for tr in unique if slot_id(tr) in sel]
    if not traces:
        set_status("Cut: select the trace(s) to cut first "
                   "(click a lane; Cmd/Ctrl-click for several).")
        return

    _ids = ", ".join(f"{tr.stats.station}.{tr.stats.channel}"
                     for tr in traces[:6])
    if len(traces) > 6:
        _ids += ", …"
    win = _st.main_window[0]
    reply = QMessageBox.question(
        win,
        "Cut Data to Dual Cursor",
        f"Trim {len(traces)} selected trace(s) ({_ids}) to:\n\n"
        f"  {t0_str}  →  {t1_str}\n\n"
        f"This replaces data in memory. Save files afterward to persist.",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if reply != QMessageBox.StandardButton.Yes:
        return

    # Trim all traces in place
    errors = []
    for tr in traces:
        try:
            tr.trim(starttime=t0_utc, endtime=t1_utc, nearest_sample=False)
        except Exception as e:
            errors.append(f"{tr.stats.station}: {e}")

    if errors:
        set_status(f"Cut: {len(errors)} error(s) — {errors[0]}")
        return

    # Invalidate per-trace state for the CUT traces only — their trimmed
    # data is now the source of truth.  Untouched traces keep their raw
    # snapshots (clearing those would re-snapshot processed data as "raw").
    cut_sids = {slot_id(tr) for tr in traces}
    for sid in cut_sids:
        _st._raw_trace_data.pop(sid, None)
        _st._trace_scales.pop(sid, None)
        _st._manual_scales.pop(sid, None)
        # Memoized peak is stale: same cache key, trimmed data
        _st._trace_peaks.pop(sid, None)
        _st._resp_peaks.pop(sid, None)   # keyed by slot id
    # Processing cache is cheap to rebuild — clear it wholesale (keys embed
    # more than the slot id, so targeted eviction isn't worth the coupling).
    _st.state["cache"].clear()

    # Update global x limits to the new time bounds across ALL loaded traces
    new_t0 = min(tr.stats.starttime.timestamp for tr in unique)
    new_t1 = max(tr.stats.endtime.timestamp   for tr in unique)
    _st.state["xlim_global"] = (new_t0, new_t1)

    # Reset scroll and view history
    _st.state["scroll_pos"] = 0
    _st._view_history.clear()
    _st._pending_xlim[0] = None

    # Remove the dual cursor — it's been consumed
    pw = _st.state.get("canvas")
    if pw and _st._dual_region[0] is not None:
        try:
            pw.removeItem(_st._dual_region[0])
        except Exception:
            pass
        _st._dual_region[0] = None

    # Notify and redraw
    sigs = _sigs_ref()
    if sigs:
        sigs.traces_changed.emit('fresh')
    redraw()
    set_status(
        f"Cut: {len(traces)} selected trace(s) trimmed to "
        f"{t0_str} → {t1_str}. Save files to persist.")