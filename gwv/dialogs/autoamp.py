# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/autoamp.py — AutoAmp batch amplitude measurement.

One click measures EVERY amplitude type GWV recognizes on every arrival
associated with any origin in the open database (deduped by arid):
seismic channels get A5_2 / MB_BB / WA / PGV / DISP_PEAK, infrasound
channels get PRES_PEAK / RMS_PRES.

Windows, filters, and per-station/channel overrides come from
gwv/data/amplitudes.json (see its _comment block).  The 'auto' section
sets the min-SNR gate and what to do with already-stored rows
('skip' or 'update' in place).

Results land in the amplitude table exactly as if measured one at a
time in the Measure Amplitude dialog; a summary dialog reports what was
stored / updated / skipped / failed and why.
"""

from PySide6.QtWidgets import (
    QApplication, QMessageBox, QDialog, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QPushButton, QCheckBox, QWidget,
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont

from .. import theme

from .. import state as _st
from ..dsp import _is_infrasound_channel
from .amplitude_dialog import (
    amp_params, amp_auto_config, AMP_CONFIG_PATH,
    _meas_a5_2, _meas_alg, _meas_mb_bb, _meas_wa, _meas_vel_peak,
    _meas_vpp, _meas_disp_peak, _meas_pres_peak, _meas_rms_pres,
)

_SEISMIC = ['A5_2', 'ALG', 'MB_BB', 'WA', 'PGV', 'VPP', 'DISP_PEAK']
_INFRA = ['PRES_PEAK', 'RMS_PRES']

_MEAS_FUNC = {
    'A5_2':      _meas_a5_2,
    'ALG':       _meas_alg,
    'MB_BB':     _meas_mb_bb,
    'WA':        _meas_wa,
    'PGV':       _meas_vel_peak,
    'VPP':       _meas_vpp,
    'DISP_PEAK': _meas_disp_peak,
    'PRES_PEAK': _meas_pres_peak,
    'RMS_PRES':  _meas_rms_pres,
}

# method → stored amptype (must match what the _meas_* functions return;
# used to pre-check existing rows before paying for a deconvolution)
_METHOD_AMPTYPE = {
    'A5_2':      'A5/2',
    'ALG':       'ALg',
    'MB_BB':     'Vmax',
    'WA':        'AML',
    'PGV':       'PGV',
    'VPP':       'Vpp',
    'DISP_PEAK': 'Ad',
    'PRES_PEAK': 'Ap',
    'RMS_PRES':  'Arms',
}


# amptype → magnitude it would feed, for amptypes with no method file
# loaded in gwv/data/magnitudes/ (shown greyed in the type dialog)
_AMPTYPE_MAG_INFO = {
    'ALg':  None,
    'AML':  'ML',
    'PGV':  None,
    'Vpp':  None,
    'Ad':   None,
    'Ap':   None,
    'Arms': None,
}


def _amptype_mags():
    """amptype → sorted list of magtypes currently available in GWV
    (from gwv/data/magnitudes/*.json)."""
    out = {}
    try:
        from ..analysis.magnitudes import load_methods
        for meth in load_methods().values():
            at = meth.get('amptype', 'A5/2')
            mt = meth.get('magtype', '?')
            out.setdefault(at, set()).add(mt)
    except Exception as e:
        print(f"  [AUTOAMP] magnitude method scan: {e}")
    return {at: sorted(mts) for at, mts in out.items()}


def _meas_type_dialog(parent, n_arids):
    """Up-front measurement-type selection.  Returns the set of chosen
    method keys, or None on cancel."""
    dlg = QDialog(parent)
    dlg.setWindowTitle("AutoAmp — Measurement Types")
    dlg.setStyleSheet(
        f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    lay = QVBoxLayout(dlg)
    lay.setSpacing(8)

    hdr = QLabel(f"{n_arids} associated arrival(s) in scope.\n"
                 "Measure only the checked amplitude types:")
    hdr.setFont(QFont("Arial", 12))
    lay.addWidget(hdr)

    avail = _amptype_mags()      # amptype → magtypes loadable in GWV now
    ok_col = theme.get('SUCCESS')
    dim_col = theme.get('FG_DIM')

    boxes = {}
    grid_w = QWidget()
    grid = QGridLayout(grid_w)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setSpacing(2)
    grid.setHorizontalSpacing(14)
    row = 0
    for title, methods in (("Seismic channels", _SEISMIC),
                           ("Infrasound channels", _INFRA)):
        t = QLabel(title)
        t.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        t.setStyleSheet(f"color:{theme.get('ACCENT')};")
        grid.addWidget(t, row, 0, 1, 2)
        row += 1
        for m in methods:
            atype = _METHOD_AMPTYPE[m]
            cb = QCheckBox(f"{m}  →  {atype}")
            cb.setFont(QFont("Courier", 12))
            cb.setChecked(True)
            boxes[m] = cb
            grid.addWidget(cb, row, 0)
            if atype in avail:
                mag = QLabel("feeds " + ", ".join(avail[atype]) + "  ✓")
                mag.setStyleSheet(f"color:{ok_col};")
            else:
                feeds = _AMPTYPE_MAG_INFO.get(atype)
                mag = QLabel(f"feeds {feeds} (not in GWV)" if feeds
                             else "no magnitude (measurement only)")
                mag.setStyleSheet(f"color:{dim_col};")
            mag.setFont(QFont("Arial", 10))
            grid.addWidget(mag, row, 1)
            row += 1
    lay.addWidget(grid_w)

    _in_bg = theme.get("BG_INPUT")
    _in_fg = theme.fg_for(_in_bg)
    all_row = QWidget()
    ar = QHBoxLayout(all_row)
    ar.setContentsMargins(0, 0, 0, 0)
    for txt, val in (("All", True), ("None", False)):
        b = QPushButton(txt)
        b.setStyleSheet(
            f"background:{_in_bg}; color:{_in_fg}; border:none; "
            f"padding:2px 10px;")
        b.clicked.connect(
            lambda _=False, v=val: [cb.setChecked(v) for cb in boxes.values()])
        ar.addWidget(b)
    ar.addStretch()
    lay.addWidget(all_row)

    btn_row = QWidget()
    br = QHBoxLayout(btn_row)
    br.setContentsMargins(0, 0, 0, 0)
    run_btn = QPushButton("Run")
    _ok_bg = theme.get("SUCCESS")
    run_btn.setStyleSheet(
        f"background:{_ok_bg}; color:{theme.fg_for(_ok_bg)}; "
        f"border:none; padding:4px 14px;")
    cancel_btn = QPushButton("Cancel")
    cancel_btn.setStyleSheet(
        f"background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 14px;")
    run_btn.clicked.connect(dlg.accept)
    cancel_btn.clicked.connect(dlg.reject)
    br.addStretch()
    br.addWidget(run_btn)
    br.addWidget(cancel_btn)
    lay.addWidget(btn_row)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    return {m for m, cb in boxes.items() if cb.isChecked()}


def run_autoamp():
    """Batch-measure all amplitude types on all associated arrivals of
    all origins in the open database."""
    from ..plot.canvas import set_status

    db = _st._db[0]
    if db is None:
        set_status('AutoAmp: no database open.')
        return
    inv = _st._inventory[0]
    if inv is None:
        set_status('AutoAmp: requires an inventory (response removal).')
        return

    origins = db.get_origins()
    if not origins:
        set_status('AutoAmp: no origins in the database.')
        return

    # All associated arids across all origins, deduped
    arids = set()
    for o in origins:
        try:
            for a in db.get_assocs_for_orid(o['orid']):
                if a.get('arid') is not None:
                    arids.add(a['arid'])
        except Exception as e:
            print(f"  [AUTOAMP] assoc read for orid {o.get('orid')}: {e}")
    if not arids:
        set_status('AutoAmp: no associated arrivals for any origin.')
        return

    arr_by_arid = {a['arid']: a for a in db.get_all_arrivals()
                   if a.get('arid') in arids}

    # Ask which measurement types to run BEFORE doing any work
    pw = _st.state.get('canvas')
    parent = pw.window() if pw is not None else None
    chosen = _meas_type_dialog(parent, len(arids))
    if chosen is None:
        set_status('AutoAmp: cancelled.')
        return
    if not chosen:
        set_status('AutoAmp: no measurement types selected.')
        return
    print(f"  [AUTOAMP] types: {sorted(chosen)}")

    auto = amp_auto_config()
    min_snr = auto['min_snr']
    policy = auto['existing']
    print(f"  [AUTOAMP] {len(arids)} arrival(s), {len(origins)} origin(s), "
          f"min_snr={min_snr:g}, existing={policy!r}")

    traces = _st.state.get('unique_traces', [])

    stored, updated, skipped, failed = [], [], [], []
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        for n, arid in enumerate(sorted(arids)):
            arr = arr_by_arid.get(arid)
            if arr is None:
                failed.append((arid, '-', '-', 'arrival row missing'))
                continue
            sta = arr.get('sta') or '-'
            chan = arr.get('chan') or '-'
            t_pick = float(arr.get('time') or 0.0)

            tr = None
            from ..picks import trace_matches_chan
            for cand in traces:
                if cand.stats.station == sta:
                    if trace_matches_chan(cand, chan):
                        tr = cand
                        break
                    if tr is None:
                        tr = cand   # station-only fallback
            if tr is None:
                failed.append((arid, sta, chan, 'no loaded trace'))
                continue

            set_status(f'AutoAmp: {sta}.{chan}  '
                       f'({n + 1}/{len(arids)})…')
            QApplication.processEvents()

            methods = [m for m in
                       (_INFRA if _is_infrasound_channel(chan)
                        else _SEISMIC)
                       if m in chosen]
            for method in methods:
                amptype = _METHOD_AMPTYPE[method]
                try:
                    existing = db.get_amplitudes_for_arid(arid, amptype)
                except Exception:
                    existing = []
                if existing and policy == 'skip':
                    skipped.append((arid, sta, method, 'already stored'))
                    continue

                w0, w1 = amp_params(method, sta, chan)['window']
                try:
                    r = _MEAS_FUNC[method](tr, inv,
                                           t_pick + w0, t_pick + w1)
                except Exception as e:
                    r = {'error': str(e)}
                if 'error' in r:
                    failed.append((arid, sta, method, r['error']))
                    continue

                snr = float(r.get('snr', -1.0))
                if min_snr > 0.0 and 0.0 <= snr < min_snr:
                    skipped.append((arid, sta, method,
                                    f'SNR {snr:.1f} < {min_snr:g}'))
                    continue

                try:
                    if existing:   # policy == 'update'
                        prev = max(existing,
                                   key=lambda e: e.get('ampid', -1))
                        db.update_amplitude(int(prev['ampid']), {
                            'amp':      round(float(r['amp']), 6),
                            'per':      round(float(r.get('per', -1.0)), 4)
                                        if r.get('per', -1.0) > 0 else -1.0,
                            'amptime':  round(float(r.get('amptime', -1.0)),
                                              3)
                                        if r.get('amptime', -1.0) > 0
                                        else -1.0,
                            'snr':      round(snr, 3) if snr > 0 else -1.0,
                            'time':     round(t_pick + w0, 3),
                            'duration': round(w1 - w0, 3),
                            'units':    r.get('units', '-'),
                            'chan':     chan[:8],
                        })
                        updated.append((arid, sta, method,
                                        r.get('label', '')))
                    else:
                        db.add_amplitude(
                            arid=arid, amp=r['amp'],
                            per=r.get('per', -1.0),
                            amptime=r.get('amptime', -1.0),
                            amptype=r.get('amptype', '-'),
                            units=r.get('units', '-'),
                            snr=snr,
                            start_=t_pick + w0,
                            duration=w1 - w0,
                            chan=chan)
                        stored.append((arid, sta, method,
                                       r.get('label', '')))
                except Exception as e:
                    failed.append((arid, sta, method, f'DB write: {e}'))
    finally:
        QApplication.restoreOverrideCursor()

    summary = (f'AutoAmp: {len(stored)} stored, {len(updated)} updated, '
               f'{len(skipped)} skipped, {len(failed)} failed '
               f'({len(arids)} arrivals)')
    set_status(summary)
    print(f'  [AUTOAMP] {summary}')
    for tag, rows in (('stored', stored), ('updated', updated),
                      ('skipped', skipped), ('failed', failed)):
        for arid, sta, method, info in rows:
            print(f'  [AUTOAMP]   {tag}: arid={arid} {sta} {method}  {info}')

    if stored or updated:
        from ..signals import _sigs_ref
        _sg = _sigs_ref()
        if _sg is not None:
            _sg.amplitudes_changed.emit()

    # Summary dialog — counts up front, per-row detail expandable
    box = QMessageBox(parent)
    box.setWindowTitle('AutoAmp')
    box.setText(summary + f'\n\nConfig: {AMP_CONFIG_PATH}')
    detail = []
    for tag, rows in (('FAILED', failed), ('SKIPPED', skipped),
                      ('UPDATED', updated), ('STORED', stored)):
        if rows:
            detail.append(f'── {tag} ({len(rows)}) ──')
            detail.extend(f'arid={arid}  {sta:<6} {method:<10} {info}'
                          for arid, sta, method, info in rows)
            detail.append('')
    box.setDetailedText('\n'.join(detail))
    box.exec()
