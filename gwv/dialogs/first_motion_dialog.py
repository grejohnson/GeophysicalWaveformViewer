# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/first_motion_dialog.py — first-motion double-couple mechanism.

Lists the P (and SH / SV) first motions of the selected origin's associated
arrivals within a distance limit, with azimuth and takeoff angle from the
chosen velocity model.  The analyst sets or edits each polarity (or fills
the blanks automatically from AutoPick picks above an SNR threshold), runs
the grid search (gwv/analysis/focmec.py), and compares the result side by
side with the bulletin mechanism for the same origin.

Nothing is written until Accept: polarities go to arrival.fm, the mechanism
to the session focal-mechanism list (project file on Save Project).
"""

import io
import numpy as np

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QGridLayout,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMessageBox, QPushButton,
    QSplitter, QTableWidget, QTableWidgetItem, QToolTip, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QFont, QPixmap, QColor, QPainter, QPen, QPolygonF
from PySide6.QtCore import Qt, QPointF, QRectF, QEvent

from obspy import UTCDateTime

from .. import state as _st
from .. import theme
from ..constants import dbg as _dbg, DEBUG
from ..analysis import focmec as fm
from ..analysis import velmodel as vm

_LOAD_MODEL = "Load model file…"
_CRITERIA = [("FOCMEC — count polarity errors", 'focmec'),
             ("FPFIT — weighted misfit", 'fpfit')]
_COLS = ["Use", "Station", "Chan", "Phase", "Dist (km)", "Az (°)",
         "Takeoff (°)", "SNR", "First motion", "Source", "Predicted", "Trace (±1 s, raw)"]
(_C_USE, _C_STA, _C_CHAN, _C_PH, _C_DIST, _C_AZ, _C_TOA, _C_SNR, _C_FM, _C_SRC,
 _C_PRED, _C_TRACE) = range(12)
_TRACE_PRE = _TRACE_POST = 1.0     # seconds shown either side of the pick (Home)
_TRACE_KEEP = 5.0                  # seconds kept either side, for Horiz −
_ZOOM_STEP = 1.5                   # Amp ± / Horiz ± factor per click
_HALF_MIN, _HALF_MAX = 0.1, _TRACE_KEEP
_GAIN_MIN, _GAIN_MAX = 1.0 / 16, 64.0
# Strip marker follows the polarity SELECTED in the First motion box, by
# what the trace does at the onset: up = C/U/+ (P), R/r (SH on T), F/f (SV
# on R); down = D/− , L/l, B/b.  Emergent shares its impulsive colour.
# Up uses the beachball's compression colour so strip and plot agree.
_SENSE_UP   = set('CU+R>rFf')
_SENSE_DOWN = set('D-L<lBb')
_DOWN_COLOR = "#58a6ff"
_UNUSED_COLOR = "#ff00ff"          # row unchecked (not used in the solution)
# Onset re-finding on the raw trace: automatic picks are often late (AIC on
# band-passed data lands on the first peak/trough, or later for emergent
# onsets — Cooter 2026-04-23: median 80 ms late), so the polarity is read at
# the first sample beyond ONSET_K × noise, searched from ONSET_SEARCH[0] s
# before to ONSET_SEARCH[1] s after the pick, with the noise measured in
# NOISE_WIN — early enough that a late pick cannot put the onset inside it.
NOISE_WIN    = (-1.5, -0.5)
ONSET_SEARCH = (-0.5, 0.3)
ONSET_K      = 4.0
# Picks with no stored arrival.snr (bulletin / analyst picks) are gated on an
# SNR measured here on the same raw trace: rms over FM_SNR_SIG s from the
# re-found onset (the pick if none) / noise σ in NOISE_WIN.
FM_SNR_SIG   = 1.0
_ROW_H = 54


def _wave_for(sense, phase):
    ps = fm.parse_sense(sense) if sense else None
    if ps:
        return 'P' if ps[0] == 'P' else 'S'
    return 'S' if (phase or '').strip()[:1] in 'Ss' else 'P'


_CHAN_RANK = {b: i for i, b in enumerate(('HH', 'BH', 'EH', 'SH', 'LH', 'HN', 'EN', 'BN'))}


def _onset_core(x, t0, sr, t_pick):
    """Pre-pick mean removed (baseline, not a filter); noise σ in NOISE_WIN;
    re-found onset = first sample in ONSET_SEARCH beyond ONSET_K·σ.
    Returns dict(t, y, noise, t_first, sign) or None."""
    i0 = int(round((t_pick - t0) * sr))
    pre = x[max(0, i0 + int(NOISE_WIN[0] * sr)): max(0, i0 + int(NOISE_WIN[1] * sr))]
    if len(pre) < 10:
        return None
    base, noise = pre.mean(), pre.std() or 1.0
    a, b = max(0, i0 - int(_TRACE_KEEP * sr)), min(len(x), i0 + int(_TRACE_KEEP * sr) + 1)
    y = x[a:b] - base
    t = (np.arange(a, b) - i0) / sr
    j0 = max(0, i0 + int(ONSET_SEARCH[0] * sr))
    win = x[j0: i0 + int(ONSET_SEARCH[1] * sr)] - base
    big = np.flatnonzero(np.abs(win) > ONSET_K * noise)
    t_first = sign = None
    if len(big):
        t_first = (j0 + big[0] - i0) / sr
        sign = 1 if win[big[0]] > 0 else -1
    k0 = max(0, i0 + int(round((t_first or 0.0) * sr)))
    sig = x[k0: k0 + max(1, int(FM_SNR_SIG * sr))] - base
    snr = (float(np.sqrt(np.mean(sig ** 2))) / noise
           if len(sig) >= 3 and pre.std() > 0 else None)
    return dict(t=t, y=y, noise=noise, t_first=t_first, sign=sign, snr=snr)


def _inv_channel(tr, epoch):
    """The loaded inventory's Channel for *tr* at *epoch*, or None."""
    inv = _st._inventory[0]
    if inv is None:
        return None
    # exact location first (blank = blank), then any location
    locs = [tr.stats.location or '']
    if not tr.stats.location:
        locs.append('*')
    for loc in locs:
        try:
            sel = inv.select(network=tr.stats.network or '*', station=tr.stats.station,
                             location=loc, channel=tr.stats.channel,
                             time=UTCDateTime(epoch))
            for net in sel:
                for sta in net:
                    for ch in sta:
                        return ch
        except Exception:
            pass
    return None


def _sitechan(sta, chan, epoch, loc='', tr=None):
    """CSS sitechan row for a channel at *epoch*: the row the trace's
    waveform is linked to (wfdisc.chanid) first, then by name — packed
    chanloc (BHZ00) before plain — or None."""
    db = _st._db[0]
    if not db:
        return None
    try:
        sc = db.get_sitechan_for_trace(
            sta, chan, loc, epoch,
            wfid=getattr(tr, '_wfid', None) if tr is not None else None)
    except Exception:
        sc = None
    if sc:
        return sc
    for c in ([chan + loc] if loc else []) + [chan]:
        try:
            sc = db.get_sitechan(sta, c, epoch)
        except Exception:
            sc = None
        if sc:
            return sc
    return None


def _polarity_sign(tr, epoch):
    """+1 normal, −1 if the channel records reversed: a vertical with dip +90
    (SEED: −90 is positive up) or a negative overall sensitivity.  Without
    StationXML, CSS sitechan vang 180 (pointing down) → −1; else +1."""
    ch = _inv_channel(tr, epoch)
    if ch is None:
        # CSS fallback: sitechan vang 180 = vertical sensor pointing down
        if tr.stats.channel[-1:] == 'Z':
            sc = _sitechan(tr.stats.station, tr.stats.channel, epoch,
                           tr.stats.location or '', tr=tr)
            vang = sc.get('vang') if sc else None
            if vang is not None and abs(float(vang) - 180.0) < 1.0:
                if DEBUG: print(f"  [FM] {tr.id}: sitechan vang={vang} → reversed")
                return -1
        return 1
    sign = 1
    if tr.stats.channel[-1:] == 'Z' and ch.dip is not None and ch.dip > 0:
        sign = -sign
    try:
        sv = ch.response.instrument_sensitivity.value
        if sv is not None and sv < 0:
            sign = -sign
    except Exception:
        pass
    return sign


def _channel_azimuth(sta, chan, epoch, tr=None):
    """Horizontal sensor azimuth (° clockwise from N): the loaded station
    metadata (StationXML) first, then sitechan hang, else N = 0 / E = 90;
    None for 1/2 channels without metadata."""
    if tr is not None:
        ch = _inv_channel(tr, epoch)
        if ch is not None and ch.azimuth is not None:
            return float(ch.azimuth)
    sc = _sitechan(sta, chan, epoch,
                   (tr.stats.location or '') if tr is not None else '', tr=tr)
    hang = sc.get('hang') if sc else None
    if hang is not None and hang != -1.0 and hang != -999.0:
        return float(hang)
    return {'N': 0.0, 'E': 90.0}.get(chan[-1:])


def _rotated_window(sta, chan_hint, t_pick, baz, comp):
    """Rotate the station's two horizontals to R (positive away from the
    event) or T (positive 90° clockwise of R — the observer's right, facing
    away from the event; SAC 'rotate to gcp'), then read the onset.
    Returns (window dict, None) or (None, reason)."""
    from ..dsp import slot_id
    if baz is None:
        return None, "no back-azimuth (station coordinates missing)"
    cand = [tr for tr in _st.state.get("unique_traces", [])
            if tr.stats.station == sta and tr.stats.channel[-1:] in 'NE12'
            and tr.stats.starttime.timestamp <= t_pick <= tr.stats.endtime.timestamp]
    groups = {}
    for tr in cand:
        groups.setdefault((tr.stats.location, tr.stats.channel[:2]), []).append(tr)
    pairs = [g for g in groups.values() if len(g) >= 2]
    if not pairs:
        return None, "no pair of horizontal channels loaded"
    want = (chan_hint or '')[:2]
    pairs.sort(key=lambda g: (g[0].stats.channel[:2] != want,
                              _CHAN_RANK.get(g[0].stats.channel[:2], 9)))
    t1, t2 = sorted(pairs[0], key=lambda tr: tr.stats.channel)[:2]
    a1 = _channel_azimuth(sta, t1.stats.channel, t_pick, t1)
    a2 = _channel_azimuth(sta, t2.stats.channel, t_pick, t2)
    if a1 is None or a2 is None:
        return None, f"orientation unknown for {t1.stats.channel}/{t2.stats.channel} (no sitechan hang)"
    # The two horizontals must be ~perpendicular.  GWV's SAC loader writes
    # hang = 0 when cmpaz is missing, so an un-oriented pair arrives as 0°/0°;
    # N/E channels then fall back to their naming convention, 1/2 are refused.
    def _orth(a, b):
        return abs(abs(((a - b) + 180.0) % 360.0 - 180.0) - 90.0) <= 15.0
    if not _orth(a1, a2):
        codes = t1.stats.channel[-1:] + t2.stats.channel[-1:]
        if sorted(codes) == ['E', 'N']:
            a1, a2 = (0.0, 90.0) if codes[0] == 'N' else (90.0, 0.0)
        else:
            return None, (f"{t1.stats.channel}/{t2.stats.channel} azimuths {a1:.0f}°/{a2:.0f}° "
                          "are not perpendicular — orientation unknown")
    if t1.stats.sampling_rate != t2.stats.sampling_rate:
        return None, "horizontal channels have different sample rates"
    sr = t1.stats.sampling_rate
    t0 = max(t1.stats.starttime.timestamp, t2.stats.starttime.timestamp)
    p1, p2 = _polarity_sign(t1, t_pick), _polarity_sign(t2, t_pick)
    x1 = p1 * np.asarray(_st._raw_trace_data.get(slot_id(t1), t1.data), float)
    x2 = p2 * np.asarray(_st._raw_trace_data.get(slot_id(t2), t2.data), float)
    o1 = int(round((t0 - t1.stats.starttime.timestamp) * sr))
    o2 = int(round((t0 - t2.stats.starttime.timestamp) * sr))
    n = min(len(x1) - o1, len(x2) - o2)
    x1, x2 = x1[o1:o1 + n], x2[o2:o2 + n]
    r1, r2 = np.radians(a1), np.radians(a2)
    north = x1 * np.cos(r1) + x2 * np.cos(r2)
    east = x1 * np.sin(r1) + x2 * np.sin(r2)
    az_c = np.radians((baz + 180.0) % 360.0 + (90.0 if comp == 'T' else 0.0))
    x = north * np.cos(az_c) + east * np.sin(az_c)
    w = _onset_core(x, t0, sr, t_pick)
    if w is None:
        return None, "not enough data before the pick"
    w['chan'] = t1.stats.channel[:2] + comp
    w['label'] = (f"{t1.stats.channel[:2]}{comp} = {t1.stats.channel}({a1:.0f}°)/"
                  f"{t2.stats.channel}({a2:.0f}°) rotated, baz {baz:.0f}°"
                  + (" · REVERSED channel corrected" if (p1 < 0 or p2 < 0) else ""))
    if w['sign'] is not None:
        w['sense'] = ({1: 'R', -1: 'L'} if comp == 'T' else {1: 'F', -1: 'B'})[w['sign']]
    else:
        w['sense'] = None
    return w, None


def _onset_window(sta, chan, t_pick):
    """RAW vertical (or the picked channel) ±1 s around the pick with the
    re-found onset; dict(t, y, noise, t_first, sense, chan) or None."""
    from ..dsp import slot_id
    cand = [tr for tr in _st.state.get("unique_traces", [])
            if tr.stats.station == sta
            and tr.stats.starttime.timestamp <= t_pick <= tr.stats.endtime.timestamp]
    chan = (chan or '').strip()
    # Arrival chan may carry a packed location (BHZ00 → BHZ at loc 00)
    from ..picks import trace_matches_chan
    exact = [tr for tr in cand if trace_matches_chan(tr, chan)]
    if not exact and chan in ('', '-'):
        # Bulletin arrivals carry no channel: use the station's vertical,
        # preferring broadband (HH, BH) over short period (EH, SH).
        zs = [tr for tr in cand if tr.stats.channel.endswith('Z')]
        rank = {b: i for i, b in enumerate(('HH', 'BH', 'EH', 'SH', 'LH', 'HN', 'EN', 'BN'))}
        exact = sorted(zs, key=lambda tr: rank.get(tr.stats.channel[:2], 9))[:1]
    for tr in exact:
        s = tr.stats
        psign = _polarity_sign(tr, t_pick)
        x = psign * np.asarray(_st._raw_trace_data.get(slot_id(tr), tr.data), float)
        w = _onset_core(x, s.starttime.timestamp, s.sampling_rate, t_pick)
        if w is None:
            return None
        w['sense'] = {1: 'C', -1: 'D'}.get(w['sign'])
        w['chan'] = s.channel
        w['label'] = s.channel + (" · REVERSED channel corrected" if psign < 0 else "")
        return w
    return None


def _row_window(r):
    """Trace window for a table row: rotated T (or R for an SV polarity) for
    S picks, the vertical / picked channel for P.  Sets r['_why'] on failure."""
    r['_why'] = None
    if r['fixed_geom'] or r['time'] is None:
        r['_why'] = "no trace (polarity from a file or saved list)"
        return None
    if _wave_for(r['sense'], r['phase']) == 'S':
        comp = 'R' if (r['sense'] or '')[:1] in 'FfBb' and r['sense'] else 'T'
        w, why = _rotated_window(r['sta'], r['chan'], r['time'], r.get('baz'), comp)
        r['_comp'], r['_why'] = comp, why
        return w
    w = _onset_window(r['sta'], r['chan'], r['time'])
    if w is None:
        r['_why'] = "no trace loaded for this pick"
    return w


class _TraceStrip(QWidget):
    """Static picture of the raw trace around one pick: shaded ±ONSET_K·σ
    noise band and pick line.  The TRACE itself is coloured by the polarity
    selected in the First motion box (live): up/compression, down/
    dilatation, magenta = row unchecked, normal = none chosen.  Yellow
    border when the observed polarity disagrees with the solution.
    Hover → tooltip explaining the colours."""

    def __init__(self, row, view=None):
        super().__init__()
        self.row = row
        # shared by every strip in the dialog: Amp ± (gain) / Horiz ± (half)
        self.view = view if view is not None else {'gain': 1.0, 'half': _TRACE_PRE}
        self.setMinimumHeight(_ROW_H - 6)
        self.setMinimumWidth(160)
        self.on_click = None       # set by the table: click → select this row

    def mousePressEvent(self, ev):
        if self.on_click is not None:
            self.on_click(ev)
            ev.accept()            # handled — don't let the table re-process it
            return
        super().mousePressEvent(ev)

    def _trace_color(self, fg):
        """(QColor, kind) for the trace line from the SELECTED polarity."""
        r = self.row
        c0 = (r.get('sense') or '')[:1]
        if not r.get('use', True):
            return QColor(_UNUSED_COLOR), 'unused'
        if c0 in _SENSE_UP:
            return QColor(theme.get("FOCAL_COMPRESSION")), 'up'
        if c0 in _SENSE_DOWN:
            return QColor(_DOWN_COLOR), 'down'
        return fg, 'none'

    def event(self, ev):
        if ev.type() == QEvent.Type.ToolTip:
            r = self.row
            _c, kind = self._trace_color(QColor(theme.get("FG_TEXT")))
            now = {'up': "red — UP: compression (C/+), SH right (R), SV forward (F)",
                   'down': "blue — DOWN: dilatation (D/−), SH left (L), SV back (B)",
                   'unused': "magenta — row unchecked (not used in the solution)",
                   'none': "normal colour — no first motion chosen"}[kind]
            QToolTip.showText(
                ev.globalPos(),
                f"{r.get('sta', '')} {r.get('phase', '')}: trace is {now}.\n\n"
                "Trace colour follows the First motion box and the Use tick:\n"
                "  red      up — compression (C, +), SH right (R), SV forward (F)\n"
                "  blue     down — dilatation (D, −), SH left (L), SV back (B)\n"
                "  magenta  row unchecked — not used\n"
                "  normal   no first motion chosen\n"
                "Emergent picks share their impulsive colour.\n"
                "Orange line = pick time; grey band = ±4× pre-pick noise.\n"
                "Yellow border = disagrees with the computed solution.",
                self)
            return True
        return super().event(ev)

    def paintEvent(self, _ev):
        r, w = self.row, self.row.get('_win')
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        p.fillRect(0, 0, W, H, QColor(theme.get("BG_CANVAS")))
        fg = QColor(theme.get("FG_TEXT"))
        if not w:
            p.setPen(QColor(theme.get("FG_DIM")))
            p.drawText(QRectF(0, 0, W, H), Qt.AlignmentFlag.AlignCenter,
                       r.get('_why') or "no trace (not loaded, or polarity from a file)")
            p.end()
            return
        half = float(self.view.get('half', _TRACE_PRE))
        gain = float(self.view.get('gain', 1.0))
        vis = np.abs(w['t']) <= half
        if vis.sum() < 2:
            vis = np.ones(len(w['t']), bool)
        tv, yv = w['t'][vis], w['y'][vis]
        # autoscale on what is visible (the kept ±5 s may hold big S waves),
        # then Amp ± gain; the painter clips anything beyond the strip
        amp = max(float(np.abs(yv).max()), 4.0 * w['noise'], 1e-12) / gain
        def X(t): return (t + half) / (2.0 * half) * (W - 1)
        def Y(v): return H / 2.0 - v / amp * (H / 2.0 - 3)
        band = QColor(theme.get("FG_DIM")); band.setAlpha(55)
        p.fillRect(QRectF(0, Y(ONSET_K * w['noise']), W,
                          Y(-ONSET_K * w['noise']) - Y(ONSET_K * w['noise'])), band)
        p.setPen(QPen(QColor(theme.get("FG_DIM")), 1, Qt.PenStyle.DotLine))
        p.drawLine(QPointF(0, H / 2.0), QPointF(W, H / 2.0))
        step = max(1, len(tv) // (2 * W))
        col, _kind = self._trace_color(fg)
        p.setPen(QPen(col, 1.0 if _kind == 'none' else 1.4))
        p.drawPolyline(QPolygonF([QPointF(X(t), Y(v)) for t, v in
                                  zip(tv[::step], yv[::step])]))
        p.setPen(QPen(QColor("#f0883e"), 1.5))
        p.drawLine(QPointF(X(0.0), 0), QPointF(X(0.0), H))
        p.setPen(fg)
        p.drawText(QRectF(4, 1, W - 8, 16), Qt.AlignmentFlag.AlignLeft,
                   f"{r['sense'] or '—'}  {r['src'] or ''}"
                   + (f"     [{w['label']}]" if w.get('label') and w['label'] != r['chan'] else ""))
        if r.get('pred') and r['sense'] and fm.parse_sense(r['sense']) and \
                fm.parse_sense(r['pred'])[1] != fm.parse_sense(r['sense'])[1]:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#ffd33d"), 3))
            p.drawRect(QRectF(1.5, 1.5, W - 3, H - 3))
        p.end()


def _project_mechanisms():
    """Focal mechanisms from the project file plus the session list."""
    try:
        from ..analysis.focal import all_mechanisms
        return all_mechanisms()
    except Exception as e:
        _dbg(2, f"first_motion: focal load swallowed: {e}")
        return list(_st.state.get("focal_mechanisms") or [])


_SEL_HALO = "#ffbf00"     # golden-yellow ring = station selected in the table


def _render_gwv_ball(res, rows, size=520, dpi=100, selected=()):
    """Lower-hemisphere beachball with the observed polarities (PNG bytes).
    Rows in *selected* (the table selection) get a large golden-yellow ring —
    bigger than, and distinct from, the thin yellow 'disagrees' outline."""
    sel_ids = {id(r) for r in selected}
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from obspy.imaging.beachball import beach
    fig, ax = plt.subplots(figsize=(size / dpi, size / dpi), dpi=dpi)
    bg = theme.get("FOCAL_BG")
    fig.patch.set_facecolor(bg); ax.set_facecolor(bg)
    ax.add_collection(beach([res['strike'], res['dip'], res['rake']], xy=(0, 0),
                            width=2.0, linewidth=1.5, zorder=1,
                            facecolor=theme.get("FOCAL_COMPRESSION"),
                            bgcolor=theme.get("FOCAL_DILATATION"),
                            edgecolor=theme.get("FOCAL_EDGE")))
    for r in rows:
        if not r['use'] or not r['sense'] or r['toa'] is None:
            continue
        az, toa = r['az'], r['toa']
        if toa > 90.0:                       # upgoing ray → antipode, lower hemisphere
            toa, az = 180.0 - toa, az + 180.0
        rad = np.sqrt(2.0) * np.sin(np.radians(toa) / 2.0)
        x, y = rad * np.sin(np.radians(az)), rad * np.cos(np.radians(az))
        wave, pol, emergent = fm.parse_sense(r['sense'])
        bad = r.get('pred') and fm.parse_sense(r['pred'])[1] != pol
        edge = '#ffd33d' if bad else 'black'
        if id(r) in sel_ids:
            ax.plot(x, y, 'o', ms=22, mfc='none', mec=_SEL_HALO, mew=3.5, zorder=4)
        if wave == 'P':
            ax.plot(x, y, 'o', ms=6 if emergent else 9,
                    mfc='black' if pol > 0 else 'white', mec=edge, mew=2 if bad else 1, zorder=5)
        else:
            ax.text(x, y, r['sense'], color=edge if bad else 'black', fontsize=10,
                    fontweight='bold', ha='center', va='center', zorder=5)
    for key, lab, col in (('P_axis', 'P', theme.get("FOCAL_P_AXIS")),
                          ('T_axis', 'T', theme.get("FOCAL_T_AXIS"))):
        tr, pl = res[key]
        rad = np.sqrt(2.0) * np.sin(np.radians(90.0 - pl) / 2.0)
        ax.text(rad * np.sin(np.radians(tr)), rad * np.cos(np.radians(tr)), lab,
                color=col, fontsize=13, fontweight='bold', ha='center', va='center', zorder=6)
    ax.set_xlim(-1.15, 1.15); ax.set_ylim(-1.15, 1.15)
    ax.set_aspect('equal'); ax.axis('off')
    buf = io.BytesIO()
    fig.savefig(buf, format='png', facecolor=bg, bbox_inches='tight', pad_inches=0.05)
    plt.close(fig)
    return buf.getvalue()


def first_motion_dialog():
    db = _st._db[0]
    if db is None:
        from ..plot.canvas import set_status
        set_status("No database open — load data and an origin first.")
        return
    origins = db.get_origins()
    if not origins:
        QMessageBox.information(_st.main_window[0], "First-Motion Mechanism",
                                "No origins in the database. Set or import an origin first.")
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — First-Motion Mechanism")
    dlg.resize(1180, 820)
    dlg.setStyleSheet(f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.Window)
    font = QFont("Arial", 11)
    _in_bg = theme.get("BG_INPUT"); _in_fg = theme.fg_for(_in_bg)
    _combo_ss = (f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}"
                 f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; }}")
    _spin_ss = f"background:{_in_bg}; color:{_in_fg}; border:none; padding:2px;"

    outer = QVBoxLayout(dlg)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.setSpacing(6)
    info = QLabel("Double-couple mechanism from first motions: P on the vertical, SH on the "
                  "transverse, SV on the radial (FOCMEC conventions). Azimuths and takeoff "
                  "angles come from the selected velocity model. Nothing is written until Accept.")
    info.setWordWrap(True); info.setFont(font)
    info.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    outer.addWidget(info)

    # ── Controls ──────────────────────────────────────────────────────────
    grid = QGridLayout(); grid.setHorizontalSpacing(10)
    outer.addLayout(grid)

    def _lbl(t):
        w = QLabel(t); w.setFont(font); return w

    orid_cb = QComboBox(); orid_cb.setStyleSheet(_combo_ss); orid_cb.setFont(font)
    for o in origins:
        from ..analysis.feregion import region_label
        _reg = region_label(o['lat'], o['lon'])
        orid_cb.addItem(f"ORID:{o['orid']}  {str(UTCDateTime(o['time']))[:19]}  "
                        f"{o['lat']:.3f}, {o['lon']:.3f}  {o['depth']:.1f} km"
                        + (f"  ·  {_reg}" if _reg else ""), o['orid'])
    if _st.state.get("orid") is not None:
        orid_cb.setCurrentIndex(max(0, orid_cb.findData(_st.state["orid"])))
    from ..widgets.model_combo import VelocityModelCombo
    # shared model list (also Locate / Predictions); CRUST1/LITHO1 auto
    # choices only here.  origin_fn resolves _origin() lazily (defined below).
    model_cb = VelocityModelCombo(include_auto=True, state_key="_fm_last_model",
                                  origin_fn=lambda: _origin())
    model_cb.setStyleSheet(_combo_ss); model_cb.setFont(font)
    model_cb.setToolTip("Velocity model for azimuths and takeoff angles. A local crustal "
                        "model matters: with the network's own model, mechanisms match "
                        "published solutions far better than with a global model.")
    crit_cb = QComboBox(); crit_cb.setStyleSheet(_combo_ss); crit_cb.setFont(font)
    for t, d in _CRITERIA:
        crit_cb.addItem(t, d)
    crit_cb.setToolTip("FOCMEC: fewest polarity errors; reported solution is the one "
                       "closest to the mean of all equally good ones.\n"
                       "FPFIT: P only; misfit weighted by pick quality and radiation "
                       "amplitude; reported solution is the single minimum.")
    step_cb = QComboBox(); step_cb.setStyleSheet(_combo_ss); step_cb.setFont(font)
    for s in (5, 2, 1):
        step_cb.addItem(f"{s}°", float(s))
    emerg_ck = QCheckBox("Include emergent (+ − l r f b)"); emerg_ck.setFont(font)
    emerg_ck.setChecked(True)
    snr_sp = QDoubleSpinBox(); snr_sp.setRange(0.0, 1000.0); snr_sp.setValue(2.0)
    snr_sp.setSingleStep(0.5); snr_sp.setStyleSheet(_spin_ss)
    snr_sp.setToolTip("Auto polarity is read only for picks whose stored SNR "
                      "(arrival.snr, written by AutoPick) is at least this value.")
    auto_btn = QPushButton("Auto polarity"); auto_btn.setFont(font)
    auto_btn.setToolTip("Fill BLANK polarities from the raw traces — P on the vertical, SH on "
                        "the transverse after rotating the horizontals to the great-circle "
                        "path (SAC 'rotate to gcp'). "
                        "(no filter). The onset is re-found near the pick — the first "
                        "sample beyond 4× the noise measured 1.5–0.5 s before it — because "
                        "automatic picks are often late. The dot in the Trace column marks "
                        "it. Analyst-set polarities are never changed. Review before Accept.")

    grid.addWidget(_lbl("Origin:"), 0, 0); grid.addWidget(orid_cb, 0, 1, 1, 3)
    grid.addWidget(_lbl("Velocity model:"), 0, 4); grid.addWidget(model_cb, 0, 5)
    grid.addWidget(_lbl("Criterion:"), 1, 0); grid.addWidget(crit_cb, 1, 1)
    grid.addWidget(_lbl("Grid step:"), 1, 2); grid.addWidget(step_cb, 1, 3)
    grid.addWidget(emerg_ck, 1, 4, 1, 2)
    grid.addWidget(_lbl("SNR ≥"), 1, 6); grid.addWidget(snr_sp, 1, 7)
    grid.addWidget(auto_btn, 1, 8)
    sol_cb = QComboBox(); sol_cb.setStyleSheet(_combo_ss); sol_cb.setFont(font)
    sol_cb.setToolTip("Saved first-motion solutions for this origin (newest first).\n"
                      "Choosing one restores its settings, first motions and result for\n"
                      "review. Editing and pressing Compute starts a new solution; the\n"
                      "saved one is never changed.")
    grid.addWidget(_lbl("Solution:"), 2, 0); grid.addWidget(sol_cb, 2, 1, 1, 5)

    # ── Table ─────────────────────────────────────────────────────────────
    tbl = QTableWidget(0, len(_COLS)); tbl.setHorizontalHeaderLabels(_COLS)
    tbl.setFont(font); tbl.verticalHeader().setVisible(False)
    tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    tbl.verticalHeader().setDefaultSectionSize(_ROW_H)
    hh = tbl.horizontalHeader()
    hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    hh.setSectionResizeMode(_C_TRACE, QHeaderView.ResizeMode.Stretch)
    top_w = QWidget(); top_l = QVBoxLayout(top_w); top_l.setContentsMargins(0, 0, 0, 0)
    top_l.addWidget(tbl, 1)

    # ── Buttons ───────────────────────────────────────────────────────────
    brow = QHBoxLayout()
    ref_btn = QPushButton("Reference mechanism…")
    ref_btn.setToolTip("Type a published strike/dip/rake to compare against when no "
                       "bulletin mechanism was imported for this origin (display only).")
    compute_btn = QPushButton("Compute"); imp_btn = QPushButton("Import FOCMEC…")
    exp_btn = QPushButton("Export FOCMEC…"); accept_btn = QPushButton("Accept")
    close_btn = QPushButton("Close")
    for b in (compute_btn, imp_btn, exp_btn, ref_btn, accept_btn, close_btn):
        b.setFont(font)
    _acc = theme.get("ACCENT"); _ok = theme.get("SUCCESS")
    compute_btn.setStyleSheet(f"background:{_acc}; color:{theme.fg_for(_acc)}; padding:4px 14px;")
    accept_btn.setStyleSheet(f"background:{_ok}; color:{theme.fg_for(_ok)}; padding:4px 14px;")
    accept_btn.setEnabled(False)
    brow.addWidget(compute_btn); brow.addWidget(imp_btn); brow.addWidget(exp_btn)
    brow.addWidget(ref_btn)
    # Trace-strip view (all strips together; no mouse zoom/drag by design)
    _view = {'gain': 1.0, 'half': _TRACE_PRE}
    view_btns = []
    for txt, tip in (("Amp +", "Increase the amplitude of every trace strip"),
                     ("Amp \u2212", "Decrease the amplitude of every trace strip"),
                     ("Horiz +", "Zoom in around the pick (shorter time span)"),
                     ("Horiz \u2212", f"Zoom out around the pick (up to \u00b1{_TRACE_KEEP:g} s)"),
                     ("Home", f"Restore the default view (\u00b1{_TRACE_PRE:g} s, autoscaled)")):
        vb = QPushButton(txt); vb.setFont(font); vb.setToolTip(tip)
        vb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        view_btns.append(vb)
    amp_up, amp_dn, hz_in, hz_out, home_btn = view_btns

    def _view_changed():
        v = _view
        hdr = tbl.horizontalHeaderItem(_C_TRACE)
        if hdr is not None:
            hdr.setText(f"Trace (\u00b1{v['half']:.3g} s, raw"
                        + (f", \u00d7{v['gain']:.3g}" if abs(v['gain'] - 1.0) > 1e-9 else "")
                        + ")")
        for i in range(tbl.rowCount()):
            w_ = tbl.cellWidget(i, _C_TRACE)
            if w_ is not None:
                w_.update()

    def _zoom(key, f, lo, hi):
        _view[key] = float(np.clip(_view[key] * f, lo, hi))
        _view_changed()

    amp_up.clicked.connect(lambda: _zoom('gain', _ZOOM_STEP, _GAIN_MIN, _GAIN_MAX))
    amp_dn.clicked.connect(lambda: _zoom('gain', 1 / _ZOOM_STEP, _GAIN_MIN, _GAIN_MAX))
    hz_in.clicked.connect(lambda: _zoom('half', 1 / _ZOOM_STEP, _HALF_MIN, _HALF_MAX))
    hz_out.clicked.connect(lambda: _zoom('half', _ZOOM_STEP, _HALF_MIN, _HALF_MAX))
    home_btn.clicked.connect(lambda: (_view.update(gain=1.0, half=_TRACE_PRE),
                                      _view_changed()))

    brow.addStretch(1)
    for vb in view_btns:
        brow.addWidget(vb)
    brow.addSpacing(12)
    brow.addWidget(accept_btn); brow.addWidget(close_btn)
    top_l.addLayout(brow)

    # ── Result: the beachball, below a draggable divider ─────────────────
    res_w = QWidget(); res_l = QVBoxLayout(res_w); res_l.setContentsMargins(0, 0, 0, 0)
    title = QLabel("GWV first-motion solution"); title.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    img = QLabel(); img.setAlignment(Qt.AlignmentFlag.AlignCenter); img.setMinimumSize(120, 120)
    txt = QLabel("Click Compute."); txt.setFont(font); txt.setWordWrap(True)
    txt.setAlignment(Qt.AlignmentFlag.AlignCenter)
    txt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    diff_lbl = QLabel(""); diff_lbl.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    diff_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    res_l.addWidget(title); res_l.addWidget(img, 1); res_l.addWidget(txt); res_l.addWidget(diff_lbl)

    # Velocity model(s) for this event's area — right third of the bottom half
    import pyqtgraph as pg
    vel_w = QWidget(); vel_l = QVBoxLayout(vel_w); vel_l.setContentsMargins(0, 0, 0, 0)
    vel_title = QLabel("Velocity model"); vel_title.setFont(QFont("Arial", 12, QFont.Weight.Bold))
    vel_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    vel_pw = pg.PlotWidget()
    vel_pw.setBackground(theme.get("BG_CANVAS"))
    vel_pw.invertY(True)
    vel_pw.setLabel('left', 'Depth', units='km')
    vel_pw.setLabel('bottom', 'Velocity', units='km/s')
    vel_pw.showGrid(x=True, y=True, alpha=0.2)
    vel_pw.addLegend(offset=(5, -5))           # lower-left: empty below the Moho at low speed
    vel_l.addWidget(vel_title); vel_l.addWidget(vel_pw, 1)
    hsplit = QSplitter(Qt.Orientation.Horizontal)
    hsplit.addWidget(res_w); hsplit.addWidget(vel_w)
    hsplit.setChildrenCollapsible(False)
    hsplit.setStyleSheet(f"QSplitter::handle {{ background:{theme.get('BORDER')}; width:5px; }}")
    _hs = _st.state.get("_fm_hsplit")
    hsplit.setSizes(_hs if _hs else [2, 1])           # beachball ⅔, velocity model ⅓
    hsplit.splitterMoved.connect(lambda *_a: (_st.state.__setitem__("_fm_hsplit", hsplit.sizes()),
                                              _fit_ball()))

    split = QSplitter(Qt.Orientation.Vertical)
    split.addWidget(top_w); split.addWidget(hsplit)
    split.setChildrenCollapsible(False)
    split.setStyleSheet(f"QSplitter::handle {{ background:{theme.get('BORDER')}; height:5px; }}")
    outer.addWidget(split, 1)
    _saved = _st.state.get("_fm_split")
    split.setSizes(_saved if _saved else [550, 450])

    def _fit_ball(*_a):
        pm = S.get('ball_pm')
        if pm is not None:
            side = max(120, min(img.width(), img.height()))
            img.setPixmap(pm.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation))

    def _split_moved(*_a):
        _st.state["_fm_split"] = split.sizes()
        _fit_ball()
    split.splitterMoved.connect(_split_moved)
    _base_resize = dlg.resizeEvent

    def _resized(ev):
        _base_resize(ev)
        _fit_ball()
    dlg.resizeEvent = _resized
    status = QLabel(""); status.setFont(font); status.setWordWrap(True)
    outer.addWidget(status)

    S = {'rows': [], 'res': None, 'fm_combos': [], 'use_checks': []}

    # ── Velocity models ──────────────────────────────────────────────────
    def _model():
        """Current velocity-model choice (item data = model name)."""
        return model_cb.model()

    def _fill_models(select=None):
        # list + ★ region tagging + Load entry live in the shared widget
        model_cb.refresh(select=select)
        model_cb.setToolTip(
            "Velocity model for azimuths and takeoff angles.\n"
            "CRUST1.0 / LITHO1.0 'at origin' build a 1-D model from the global model\n"
            "under the epicentre (downloaded once); the combined choice uses CRUST1.0\n"
            "for crustal phases (Pg, Sg/Lg) and LITHO1.0 for Pn/Sn.\n"
            "★ = a model you tagged for this origin's Flinn-Engdahl region.")

    def _model_changed(_name=None):
        # "Load model file…" is handled inside the widget (import → select)
        _st.state["_fm_last_model"] = _model()
        _recompute_geometry()

    # ── Rows ──────────────────────────────────────────────────────────────
    def _origin():
        orid = orid_cb.currentData()
        return next(o for o in origins if o['orid'] == orid)

    def _load_rows():
        o = _origin()
        arr = {p['arid']: p for p in db.get_all_picks()}
        try:
            from ..analysis.focal import fm_sources
            srcs = fm_sources()
        except Exception as e:
            _dbg(2, f"first_motion: fm_sources swallowed: {e}")
            srcs = {}
        rows = []
        for a in db.get_associated_picks(o['orid']):
            p = arr.get(a.get('arid'))
            if p is None:
                continue
            phase = (a.get('phase') or p.get('iphase') or '').strip()
            if phase[:1] not in 'PpSs':
                continue
            sense = fm.fm_to_sense(p.get('fm'))
            snr = p.get('snr')
            rows.append(dict(arid=p['arid'], sta=p['sta'], chan=p.get('chan', ''),
                             phase=phase, time=p['time'], sense=sense or '',
                             src=(srcs.get(str(p['arid'])) or 'analyst') if sense else '',
                             snr=snr if snr is not None and snr > 0 else None,
                             use=True, az=None, toa=None, dist=None, pred=None,
                             fixed_geom=False))
        # Count each station's first motion once per wave: AutoPick can write
        # P and Pg (or S and Sg) at one onset, and co-located sensors
        # (IU.COLA.00 / .10 → BHZ00 / BHZ10) each get a pick.  Highest SNR
        # is checked (as Locate keeps), ties → earliest; the others stay
        # listed but unchecked.
        grp = {}
        for r in rows:
            grp.setdefault((r['sta'], _wave_for(r['sense'], r['phase'])),
                           []).append(r)
        for rs in grp.values():
            best = max(rs, key=lambda r: (r['snr'] if r['snr'] is not None
                                          else -1.0, -r['time']))
            for r in rs:
                if r is not best:
                    r['use'] = False
                    r['dup'] = True
        S['rows'] = rows
        _recompute_geometry()

    def _recompute_geometry():
        o = _origin(); model = _model()
        if model == _LOAD_MODEL:
            return
        if model in vm.AUTO_CHOICES:
            from PySide6.QtWidgets import QApplication
            status.setText(f"Preparing {model} for this origin (first use downloads and builds it)…")
            QApplication.processEvents()
        try:
            resolve = {ph: vm.model_for(model, o['lat'], o['lon'], ph)
                       for ph in {r['phase'] for r in S['rows']} | {'P'}}
        except Exception as e:
            status.setText(f"{model} unavailable ({e}) — using iasp91.")
            resolve = {}
        n_nocoord = 0
        for r in S['rows']:
            if r['fixed_geom']:
                continue
            site = db.get_site(r['sta'], o['time'])
            if not site:
                r['az'] = r['toa'] = r['dist'] = None
                n_nocoord += 1
                continue
            az, toa, dkm = vm.takeoff_azimuth(o['lat'], o['lon'], o['depth'],
                                              site['lat'], site['lon'],
                                              resolve.get(r['phase'], 'iasp91' if model in vm.AUTO_CHOICES else model),
                                              _wave_for(r['sense'], r['phase']),
                                              phase=r['phase'])
            r['az'], r['toa'], r['dist'] = az, toa, dkm
            from obspy.geodetics import gps2dist_azimuth
            r['baz'] = gps2dist_azimuth(site['lat'], site['lon'], o['lat'], o['lon'])[1]
        _populate()
        _plot_models()
        n_dup = sum(1 for r in S['rows'] if r.get('dup'))
        msg = f"{len(S['rows'])} P/S arrival(s) associated with ORID:{o['orid']}."
        if n_dup:
            msg += (f"  {n_dup} later pick(s) of the same wave at the same station "
                    "left unchecked (one first motion per station).")
        if n_nocoord:
            msg += f"  {n_nocoord} without station coordinates (Data ▸ Fetch Missing Coordinates)."
        status.setText(msg)

    def _plot_models():
        """Vp (solid) and Vs (dashed) of the model(s) in use for this origin,
        iasp91 faint for reference, the event depth and each Moho."""
        vel_pw.clear()
        try:
            o = _origin(); choice = _model()
            if choice == _LOAD_MODEL:
                return
            if choice == vm.AUTO_BOTH:
                shown = [(vm.crust1_model(o['lat'], o['lon']), "CRUST1.0 (crustal)"),
                         (vm.litho1_model(o['lat'], o['lon']), "LITHO1.0 (Pn/Sn)")]
            elif choice in vm.AUTO_CHOICES:
                shown = [(vm.model_for(choice, o['lat'], o['lon'], 'P'), choice.split(' at ')[0])]
            else:
                shown = [(choice, choice)]
            if choice != 'iasp91':
                shown.append(('iasp91', 'iasp91'))
            dmax = max(60.0, float(o['depth'] or 0) + 20.0)
            cols = ['#58a6ff', '#f0883e', '#8b949e']
            for i, (name, label) in enumerate(shown):
                pts, moho = vm.velocity_profile(name, dmax + 5.0)
                col = cols[min(i, len(cols) - 1)]
                ref = name == 'iasp91' and choice != 'iasp91'
                pen_p = pg.mkPen(col, width=1 if ref else 2,
                                 style=Qt.PenStyle.DotLine if ref else Qt.PenStyle.SolidLine)
                pen_s = pg.mkPen(col, width=1, style=Qt.PenStyle.DashLine)
                z = [q[0] for q in pts]
                vel_pw.plot([q[1] for q in pts], z, pen=pen_p, name=f"{label} Vp")
                if not ref:
                    vel_pw.plot([q[2] for q in pts], z, pen=pen_s, name=f"{label} Vs")
                if moho is not None and moho <= dmax and not ref:
                    t = pg.TextItem(f"Moho {moho:.1f}", color=col, anchor=(1, 1))
                    t.setPos(9.0, moho); vel_pw.addItem(t)
                    vel_pw.addItem(pg.InfiniteLine(pos=moho, angle=0,
                                                   pen=pg.mkPen(col, width=1, style=Qt.PenStyle.DotLine)))
            dep = float(o['depth'] or 0)
            vel_pw.addItem(pg.InfiniteLine(pos=dep, angle=0, pen=pg.mkPen('#ffd33d', width=2)))
            et = pg.TextItem(f"event {dep:.1f} km", color='#ffd33d', anchor=(0, 1))
            et.setPos(0.3, dep); vel_pw.addItem(et)
            vel_pw.setYRange(0, dmax, padding=0); vel_pw.setXRange(0, 9.5, padding=0)
            from ..analysis.feregion import region_label
            vel_title.setText(f"Velocity model — {region_label(o['lat'], o['lon'], number=False)}")
        except Exception as e:
            _dbg(2, f"first_motion: velocity plot swallowed: {e}")

    def _in_range(r):
        # No distance limit: every associated P/S arrival is listed (stations
        # without coordinates show "—" and cannot be used until fetched).
        return True

    def _populate():
        tbl.setRowCount(0); S['fm_combos'] = []; S['use_checks'] = []
        vis = [r for r in S['rows'] if _in_range(r)]
        S['vis'] = vis
        tbl.setRowCount(len(vis))
        for i, r in enumerate(vis):
            if '_win' not in r:
                r['_win'] = _row_window(r)
                if r['_win'] and r['chan'] in ('', '-') and r['_win']['chan'][-1:] == 'Z':
                    r['chan'] = r['_win']['chan']        # bulletin pick → channel used
            snr_m = (r['_win'] or {}).get('snr')
            ck = QCheckBox(); ck.setChecked(r['use'])
            ck.toggled.connect(lambda v, r=r: r.__setitem__('use', v))
            tbl.setCellWidget(i, _C_USE, ck)
            vals = {_C_STA: r['sta'], _C_CHAN: r['chan'], _C_PH: r['phase'],
                    _C_DIST: f"{r['dist']:.1f}" if r['dist'] is not None else "—",
                    _C_AZ: f"{r['az']:.1f}" if r['az'] is not None else "—",
                    _C_TOA: f"{r['toa']:.1f}" if r['toa'] is not None else "no ray",
                    _C_SNR: (f"{r['snr']:.1f}" if r['snr'] else
                             f"~{snr_m:.1f}" if snr_m is not None else "—"),
                    _C_SRC: r['src'] or "—", _C_PRED: r['pred'] or ""}
            for c, v in vals.items():
                it = QTableWidgetItem(str(v))
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if c == _C_PRED and r['pred'] and r['sense'] and \
                        fm.parse_sense(r['pred'])[1] != fm.parse_sense(r['sense'])[1]:
                    it.setForeground(QColor("#ffd33d"))
                    it.setToolTip("Disagrees with the observed first motion")
                if c == _C_SNR:
                    it.setToolTip(
                        "Stored arrival.snr (AutoPick: signal / pre-onset noise rms,\n"
                        "band-passed)." if r['snr'] else
                        f"~ = measured here on the raw trace (no arrival.snr stored):\n"
                        f"rms over {FM_SNR_SIG:g} s from the onset / noise σ "
                        f"{NOISE_WIN[0]:g} to {NOISE_WIN[1]:g} s.\n"
                        "Used by Auto polarity's SNR gate; not written to the database.")
                tbl.setItem(i, c, it)
            cb = QComboBox(); cb.setStyleSheet(_combo_ss); cb.setFont(font)
            # only what is readable for this pick: P senses on a vertical,
            # SH/SV when the station has horizontals (stored values kept)
            from ..picks import fill_fm_combo, station_has_horizontals
            fill_fm_combo(cb, r['sense'] or '', r['phase'], r['chan'],
                          station_has_horizontals(r['sta'], r['time']))
            if '_win' not in r:
                r['_win'] = _row_window(r)
                if r['_win'] and r['chan'] in ('', '-') and r['_win']['chan'][-1:] == 'Z':
                    r['chan'] = r['_win']['chan']        # bulletin pick → channel used
                    tbl.setItem(i, _C_CHAN, QTableWidgetItem(r['chan']))
            strip = _TraceStrip(r, _view)
            strip.on_click = (lambda ev, row=i: tbl.selectRow(row)
                              if not (ev.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                                        | Qt.KeyboardModifier.MetaModifier))
                              else tbl.selectionModel().select(
                                  tbl.model().index(row, 0),
                                  tbl.selectionModel().SelectionFlag.Toggle
                                  | tbl.selectionModel().SelectionFlag.Rows))
            tbl.setCellWidget(i, _C_TRACE, strip)
            ck.toggled.connect(lambda _v, strip=strip: strip.update())   # magenta ⇄ colour

            def _set(_i, r=r, cb=cb, row=i, strip=strip):
                r['sense'] = cb.currentData() or ''
                r['src'] = 'analyst' if r['sense'] else ''
                tbl.item(row, _C_SRC).setText(r['src'] or "—")
                if r.get('_comp'):                     # S row: SV ↔ SH changes R/T
                    want = 'R' if r['sense'][:1] in 'FfBb' and r['sense'] else 'T'
                    if want != r['_comp']:
                        r['_win'] = _row_window(r)
                strip.update()
            cb.currentIndexChanged.connect(_set)
            tbl.setCellWidget(i, _C_FM, cb)

    # ── Actions ──────────────────────────────────────────────────────────
    def _auto():
        """Read every non-analyst first motion at the CURRENT pick time: blank
        rows are filled and automatic ones (auto / auto-analyst) re-read, so
        picks moved since the last run get a fresh reading.  Polarities the
        analyst set or changed are never touched."""
        thr = snr_sp.value()
        n_set = n_same = n_changed = n_moved = n_low = n_none = n_cleared = 0
        now = {p['arid']: p['time'] for p in db.get_all_picks()}
        for r in S['rows']:                        # picks moved in the main window
            t_db = now.get(r.get('arid'))
            if t_db is not None and r.get('time') is not None and abs(t_db - r['time']) > 1e-4:
                r['time'] = t_db
                r.pop('_win', None)
                r['_moved'] = True
                n_moved += 1
        for r in S.get('vis', []):
            if not r['use'] or r['src'] == 'analyst' or r['src'] == 'file':
                continue
            is_s = _wave_for('', r['phase']) == 'S'
            from ..picks import _is_z
            if not is_s and not _is_z(r['chan']):   # packed BHZ00 counts
                continue
            if '_win' not in r:
                r['_win'] = _row_window(r)
            w = r['_win']
            # stored arrival.snr first; else the SNR measured on this trace
            snr = r['snr'] if r['snr'] is not None else (w or {}).get('snr')
            if (snr is None and w is not None) or (snr is not None and snr < thr):
                n_low += 1
                continue
            # no trace and nothing stored → falls through as unreadable
            s = w.get('sense') if w else None
            moved = r.pop('_moved', False)
            if not s:
                if moved and r['sense']:
                    # the pick moved and nothing readable is there now — an
                    # automatic polarity from the old pick time no longer applies
                    r['sense'], r['src'] = '', ''
                    n_cleared += 1
                else:
                    n_none += 1
                continue
            if not r['sense']:
                r['sense'], r['src'] = s, 'auto'
                n_set += 1
            elif s == r['sense']:
                n_same += 1                         # unchanged: keeps auto / auto-analyst
            else:
                r['sense'], r['src'] = s, 'auto'    # changed → needs review again
                n_changed += 1
        if sol_cb.currentData() is not None and (n_set or n_changed or n_cleared):
            sol_cb.blockSignals(True); sol_cb.setCurrentIndex(0); sol_cb.blockSignals(False)
            _clear_result()
        _populate()
        status.setText(
            f"Auto polarity: {n_set} new, {n_changed} changed, {n_same} unchanged"
            + (f" ({n_moved} pick(s) had moved)" if n_moved else "")
            + (f"; {n_cleared} cleared — moved pick with no readable onset" if n_cleared else "")
            + f"; {n_low} skipped (SNR below {thr:g}, stored or measured); {n_none} unreadable, "
            "trace not loaded, or horizontals not rotatable. Analyst polarities were not "
            "touched. Review the 'auto' rows before Accept.")

    def _obs():
        out = []
        for r in S.get('vis', []):
            if r['use'] and r['sense'] and r['toa'] is not None and r['az'] is not None:
                out.append(dict(sta=r['sta'], az=r['az'], toa=r['toa'], sense=r['sense'], row=r))
        return out

    def _compute():
        obs = _obs()
        if len(obs) < 3:
            status.setText("Need at least 3 usable first motions (checked, with a polarity and a ray).")
            return
        crit = crit_cb.currentData()
        res = fm.grid_search(obs, step=step_cb.currentData(),
                             include_emergent=emerg_ck.isChecked(), criterion=crit)
        if res is None:
            status.setText("Not enough usable polarities for this criterion.")
            return
        S['res'] = res
        for r in S['rows']:
            r['pred'] = None
        for o in obs:
            w = fm.parse_sense(o['sense'])[0]
            o['row']['pred'] = fm.predicted_sense(res['strike'], res['dip'], res['rake'],
                                                  o['az'], o['toa'], w)
        _populate()
        _show_results()
        accept_btn.setEnabled(True)
        sol_cb.blockSignals(True); sol_cb.setCurrentIndex(0); sol_cb.blockSignals(False)
        S['summary'] = (f"{res['n_obs']} first motions; {res['n_errors']} disagree"
                        + (f" ({', '.join(res['error_stations'])})" if res['error_stations'] else "")
                        + f";  {res['n_acceptable']} equally good grid solutions within "
                        f"{res['max_axis_dev']:.0f}° (P/T axes).")
        status.setText(S['summary'])

    def _selected_rows():
        vis = S.get('vis', [])
        return [vis[ix.row()] for ix in tbl.selectionModel().selectedRows()
                if ix.row() < len(vis)]

    def _redraw_ball():
        """Re-render the sphere only (table selection changed)."""
        res = S.get('res')
        if res is None:
            return
        pm = QPixmap(); pm.loadFromData(_render_gwv_ball(res, S['rows'], size=520,
                                                         selected=_selected_rows()))
        S['ball_pm'] = pm
        _fit_ball()

    from PySide6.QtCore import QTimer
    _sel_timer = QTimer(dlg); _sel_timer.setSingleShot(True); _sel_timer.setInterval(60)
    _sel_timer.timeout.connect(_redraw_ball)
    tbl.itemSelectionChanged.connect(_sel_timer.start)

    def _show_results():
        res = S['res']
        pm = QPixmap(); pm.loadFromData(_render_gwv_ball(res, S['rows'], size=520,
                                                         selected=_selected_rows()))
        S['ball_pm'] = pm
        _fit_ball()
        p2 = res['plane2']
        txt.setText(f"NP1 {res['strike']:.0f}/{res['dip']:.0f}/{res['rake']:.0f}   "
                    f"NP2 {p2[0]:.0f}/{p2[1]:.0f}/{p2[2]:.0f}\n"
                    f"P {res['P_axis'][0]:.0f}/{res['P_axis'][1]:.0f}   "
                    f"T {res['T_axis'][0]:.0f}/{res['T_axis'][1]:.0f}   "
                    f"({crit_cb.currentText().split(' —')[0]}, {_model()})"
                    + (f"\nModel: {vm.short_citation_for(_model())}"
                       if vm.short_citation_for(_model()) else ""))
        txt.setToolTip(vm.citation_for(_model()))
        # Comparison with the bulletin (or typed reference) mechanism — one line
        orid = orid_cb.currentData()
        ref = _st.state.get("_fm_reference", {}).get(orid)
        bull = [m for m in _project_mechanisms()
                if m.get("orid") == orid and m.get("method") != "first-motion"]
        m = ref or (bull[0] if bull else None)
        if not m:
            diff_lbl.setText("")
            return
        ang = fm.mechanism_difference((res['strike'], res['dip'], res['rake']),
                                      (m.get('strike1', 0), m.get('dip1', 0), m.get('rake1', 0)))
        diff_lbl.setText(f"Rotation from {m.get('auth', 'reference')} "
                         f"{m.get('strike1', 0):.0f}/{m.get('dip1', 0):.0f}/{m.get('rake1', 0):.0f}: "
                         f"{ang:.0f}°")

    def _accept():
        res = S['res']
        if res is None:
            return
        orid = orid_cb.currentData()
        n_fm = 0
        srcs = {}
        for r in S['rows']:
            if r.get('arid') is None:
                continue
            if r['sense'] and r['src'] == 'auto':
                r['src'] = 'auto-analyst'          # automatic, reviewed and kept
            if r['sense']:
                srcs[r['arid']] = r['src'] or 'analyst'
            db.update_pick(r['arid'], fm=fm.sense_to_fm(r['sense']))
            n_fm += 1
            for p in _st._db_picks:
                if p.get('arid') == r['arid']:
                    p['fm'] = r['sense'] or None
        p2 = res['plane2']
        mech = {
            "orid": orid, "strike1": res['strike'], "dip1": res['dip'], "rake1": res['rake'],
            "strike2": round(p2[0], 2), "dip2": round(p2[1], 2), "rake2": round(p2[2], 2),
            "p_axis": {"azimuth": res['P_axis'][0], "plunge": res['P_axis'][1]},
            "t_axis": {"azimuth": res['T_axis'][0], "plunge": res['T_axis'][1]},
            "auth": "GWV", "method": "first-motion", "evaluation_mode": "manual",
            "criterion": crit_cb.currentData(), "velocity_model": _model(),
            "velocity_model_citation": vm.citation_for(_model()),
            "grid_step": res['step'], "n_polarities": res['n_obs'],
            "n_errors": res['n_errors'], "n_acceptable": res['n_acceptable'],
            "max_axis_dev": round(res['max_axis_dev'], 1),
            # Exactly what this solution was computed from (reproducible even
            # if the arrivals' polarities are edited later).
            "polarities": [
                {"sta": o['sta'], "chan": o['row'].get('chan', ''),
                 "phase": o['row'].get('phase', ''), "arid": o['row'].get('arid'),
                 "sense": o['sense'], "source": o['row'].get('src', ''),
                 "azimuth": round(o['az'], 2), "takeoff": round(o['toa'], 2),
                 "dist_km": (round(o['row']['dist'], 2)
                             if o['row'].get('dist') is not None else None),
                 "predicted": o['row'].get('pred')}
                for o in _obs()],
        }
        from ..analysis.focal import add_mechanisms, set_fm_sources
        add_mechanisms([mech])
        set_fm_sources(srcs)
        _populate()
        try:
            from ..picks import refresh_picks
            refresh_picks()
        except Exception as e:
            _dbg(2, f"first_motion: refresh_picks swallowed: {e}")
        status.setText(S.get('summary', '') + f"\nAccepted as FOCID:{mech['focid']} for "
                       f"ORID:{orid} — written to the project on Save Project; first motions "
                       f"updated on {n_fm} arrival(s).")
        proj = _st._project[0]
        if proj is not None:
            proj.dirty = True
        _fill_solutions(select=mech['focid'])
        accept_btn.setEnabled(False)

    # ── Saved solutions ──────────────────────────────────────────────────
    def _saved_for_origin():
        orid = orid_cb.currentData()
        return sorted([m for m in _project_mechanisms()
                       if m.get("orid") == orid and m.get("method") == "first-motion"],
                      key=lambda m: m.get("focid", 0), reverse=True)

    def _fill_solutions(select=None):
        """select: 'latest' → show the newest saved solution; a focid → just
        make it current (already on screen); None → 'New solution'."""
        saved = _saved_for_origin()
        sol_cb.blockSignals(True)
        sol_cb.clear()
        sol_cb.addItem("New solution (unsaved)", None)
        for m in saved:
            n_err = m.get("n_errors", "?")
            sol_cb.addItem(f"FOCID:{m.get('focid')} · {m.get('velocity_model', '?')} · "
                           f"{(m.get('criterion') or '?').upper()} · "
                           f"{m.get('strike1', 0):.0f}/{m.get('dip1', 0):.0f}/{m.get('rake1', 0):.0f} · "
                           f"{m.get('n_polarities', '?')} first motions, {n_err} disagree",
                           m.get("focid"))
        if select == 'latest' and saved:
            sol_cb.setCurrentIndex(1)
        elif select not in (None, 'latest'):
            sol_cb.setCurrentIndex(max(0, sol_cb.findData(select)))
        sol_cb.blockSignals(False)
        if select == 'latest' and saved:
            _show_saved(saved[0])

    def _clear_result():
        S['res'] = None; S['ball_pm'] = None
        img.clear(); txt.setText("Click Compute."); diff_lbl.setText("")
        accept_btn.setEnabled(False)

    def _show_saved(m):
        """Restore a saved solution exactly as accepted, for review."""
        for cb, val in ((crit_cb, m.get('criterion')), (step_cb, m.get('grid_step'))):
            i = cb.findData(val) if val is not None else -1
            if i >= 0:
                cb.blockSignals(True); cb.setCurrentIndex(i); cb.blockSignals(False)
        mdl, note = m.get('velocity_model'), ""
        if mdl and model_cb.findData(mdl) >= 0:
            model_cb.blockSignals(True)
            model_cb.setCurrentIndex(model_cb.findData(mdl))
            model_cb.blockSignals(False)
            _st.state["_fm_last_model"] = mdl
        elif mdl:
            note = (f"  Velocity model '{mdl}' is not installed here — showing the saved "
                    "azimuths and takeoff angles.")
        pols = m.get('polarities') or []
        legacy = not pols
        if legacy:
            # Saved before solutions recorded their first-motion list: show the
            # first motions now stored on the arrivals (one per station), with
            # the saved mechanism's predictions.
            _load_rows()
            note += ("  This solution was saved before GWV recorded which first motions "
                     "it used — showing the first motions currently on the arrivals.")
        by_arid = {pp.get('arid'): pp for pp in pols if pp.get('arid') is not None}
        S['rows'] = [r for r in S['rows'] if not r.get('from_saved')]
        have = set()
        for r in ([] if legacy else S['rows']):
            pp = by_arid.get(r.get('arid'))
            r['use'] = pp is not None
            r['pred'] = pp.get('predicted') if pp else None
            if pp:
                have.add(r['arid'])
                r['sense'] = pp.get('sense') or ''
                r['src'] = pp.get('source') or r['src']
                if note:                         # model missing → keep saved geometry
                    r['az'], r['toa'], r['fixed_geom'] = pp.get('azimuth'), pp.get('takeoff'), True
        for pp in pols:                          # imported (no arrival) or arrival deleted since
            if pp.get('arid') is None or pp.get('arid') not in have:
                S['rows'].append(dict(arid=None, sta=pp.get('sta', '?'), chan=pp.get('chan', ''),
                                      phase=pp.get('phase', 'saved'), time=None,
                                      sense=pp.get('sense', ''), src=pp.get('source', 'saved'),
                                      snr=None, use=True, az=pp.get('azimuth'),
                                      toa=pp.get('takeoff'), dist=pp.get('dist_km'),
                                      pred=pp.get('predicted'), fixed_geom=True, from_saved=True))
        _recompute_geometry()
        if legacy:
            pols = []
            for r in S.get('vis', []):
                if r['use'] and r['sense'] and r['toa'] is not None and r['az'] is not None:
                    w = fm.parse_sense(r['sense'])[0]
                    r['pred'] = fm.predicted_sense(m['strike1'], m['dip1'], m['rake1'],
                                                   r['az'], r['toa'], w)
                    pols.append(dict(sta=r['sta'], sense=r['sense'], predicted=r['pred']))
            _populate()
        pa, ta = m.get('p_axis') or {}, m.get('t_axis') or {}
        if pa.get('azimuth') is None or ta.get('azimuth') is None:
            P_, T_ = fm.pt_axes(m['strike1'], m['dip1'], m['rake1'])
            pa = dict(zip(('azimuth', 'plunge'), fm._trend_plunge(P_)))
            ta = dict(zip(('azimuth', 'plunge'), fm._trend_plunge(T_)))
        errs = [f"{pp.get('sta')} ({fm.parse_sense(pp['sense'])[0]})" for pp in pols
                if pp.get('predicted') and pp.get('sense') and fm.parse_sense(pp['sense'])
                and fm.parse_sense(pp['predicted'])[1] != fm.parse_sense(pp['sense'])[1]]
        S['res'] = dict(strike=m['strike1'], dip=m['dip1'], rake=m['rake1'],
                        plane2=fm.auxiliary_plane(m['strike1'], m['dip1'], m['rake1']),
                        P_axis=(pa['azimuth'], pa['plunge']), T_axis=(ta['azimuth'], ta['plunge']),
                        n_obs=m.get('n_polarities', len(pols)), n_errors=m.get('n_errors', len(errs)),
                        n_acceptable=m.get('n_acceptable', 0),
                        max_axis_dev=m.get('max_axis_dev', 0.0), error_stations=errs,
                        step=m.get('grid_step'))
        _show_results()
        accept_btn.setEnabled(False)
        S['summary'] = (f"Saved solution FOCID:{m.get('focid')} — {S['res']['n_obs']} first "
                        f"motions, {S['res']['n_errors']} disagree"
                        + (f" ({', '.join(errs)})" if errs else "") + ".")
        status.setText(S['summary'] + "  Edit and press Compute to make a new solution." + note)

    def _solution_changed(_i):
        focid = sol_cb.currentData()
        if focid is None:
            _load_rows()
            _clear_result()
            status.setText("New solution: first motions as stored on the arrivals.")
            return
        m = next((x for x in _saved_for_origin() if x.get("focid") == focid), None)
        if m:
            _show_saved(m)

    def _reference():
        orid = orid_cb.currentData()
        cur = _st.state.get("_fm_reference", {}).get(orid)
        txt, ok = QInputDialog.getText(
            dlg, "Reference mechanism",
            "Published solution for this origin — strike / dip / rake [, label]:",
            text=(f"{cur['strike1']:g}/{cur['dip1']:g}/{cur['rake1']:g}, {cur['auth']}"
                  if cur else ""))
        if not ok or not txt.strip():
            return
        parts = txt.split(',', 1)
        try:
            s_, d_, r_ = (float(x) for x in parts[0].replace(' ', '').split('/'))
        except ValueError:
            status.setText("Enter the mechanism as strike/dip/rake, e.g. 42/80/169, USGS")
            return
        s2, d2, r2 = fm.auxiliary_plane(s_, d_, r_)
        _st.state.setdefault("_fm_reference", {})[orid] = dict(
            orid=orid, strike1=s_, dip1=d_, rake1=r_, strike2=s2, dip2=d2, rake2=r2,
            auth=(parts[1].strip() if len(parts) > 1 else "reference"))
        if S['res'] is not None:
            _show_results()
        status.setText(f"Reference mechanism {s_:g}/{d_:g}/{r_:g} set for ORID:{orid} "
                       "(display only, not saved).")

    def _import():
        path, _ = QFileDialog.getOpenFileName(dlg, "Import FOCMEC polarity file", "",
                                              "FOCMEC input (*.dat *.inp *.txt);;All files (*)")
        if not path:
            return
        obs = fm.read_focmec_input(path)
        for o in obs:
            S['rows'].append(dict(arid=None, sta=o['sta'], chan='', phase='file', time=None,
                                  sense=o['sense'], src='file', snr=None, use=True,
                                  az=o['az'], toa=o['toa'], dist=None, pred=None,
                                  fixed_geom=True))
        _populate()
        status.setText(f"Imported {len(obs)} polarities from {path.split('/')[-1]} "
                       "(azimuth and takeoff angle taken from the file).")

    def _export():
        obs = _obs()
        if not obs:
            status.setText("No usable first motions to export.")
            return
        path, _ = QFileDialog.getSaveFileName(dlg, "Export FOCMEC polarity file",
                                              f"orid{orid_cb.currentData()}.dat",
                                              "FOCMEC input (*.dat)")
        if not path:
            return
        o = _origin()
        fm.write_focmec_input(obs, path, comment=f"GWV ORID:{o['orid']} "
                              f"{str(UTCDateTime(o['time']))[:19]} {o['lat']:.4f} "
                              f"{o['lon']:.4f} {o['depth']:.2f} model={_model()}")
        status.setText(f"Wrote {len(obs)} polarities to {path}.")

    orid_cb.currentIndexChanged.connect(lambda _i: (_fill_models(select=_model()), _load_rows(),
                                                    _clear_result(), _fill_solutions('latest')))
    sol_cb.currentIndexChanged.connect(_solution_changed)
    model_cb.modelChanged.connect(_model_changed)
    auto_btn.clicked.connect(_auto)
    compute_btn.clicked.connect(_compute)
    accept_btn.clicked.connect(_accept)
    imp_btn.clicked.connect(_import)
    exp_btn.clicked.connect(_export)
    ref_btn.clicked.connect(_reference)
    close_btn.clicked.connect(dlg.accept)

    _fill_models()
    _load_rows()
    _fill_solutions('latest')
    dlg.show()
    _st.state["_first_motion_dlg"] = dlg


# ── Velocity model import ────────────────────────────────────────────────────

def velocity_model_import_dialog(parent, origin=None):
    """Load a model file, map its columns if needed, preview, and save.
    Returns the saved model name, or None."""
    path, _ = QFileDialog.getOpenFileName(parent, "Load velocity model", "", "All files (*)")
    if not path:
        return None
    det = vm.read_model_file(path)
    if det and 'points' in det:            # whole-Earth TauP model — no splice
        name, ok = QInputDialog.getText(parent, "Velocity model",
                                        f"Whole-Earth {det['format']} model. Save as:",
                                        text=path.split('/')[-1].rsplit('.', 1)[0])
        if not ok or not name.strip():
            return None
        return vm.build_model(name, points=det['points'], source=path)

    table = vm.read_numeric_table(path)
    dlg = QDialog(parent)
    dlg.setWindowTitle("Velocity Model Import")
    dlg.resize(820, 620)
    dlg.setStyleSheet(f"background:{theme.get('BG_PANEL')}; color:{theme.get('FG_TEXT')};")
    font = QFont("Arial", 11)
    _in_bg = theme.get("BG_INPUT"); _in_fg = theme.fg_for(_in_bg)
    _combo_ss = (f"QComboBox {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:2px; }}"
                 f"QComboBox QAbstractItemView {{ background:{_in_bg}; color:{_in_fg}; }}")
    lay = QVBoxLayout(dlg)
    head = QLabel(f"<b>{path.split('/')[-1]}</b> — " + (
        f"recognized as <b>{det['format']}</b>." if det else
        "format not recognized: say which column is which below."))
    head.setFont(font); lay.addWidget(head)

    # Column mapping (always available; prefilled off when the file was recognized)
    map_ck = QCheckBox("Map columns myself (overrides the detected format)")
    map_ck.setFont(font); map_ck.setChecked(det is None)
    lay.addWidget(map_ck)
    mrow = QHBoxLayout()
    ncol = max((len(r) for r in table), default=0)
    cols = [f"column {i + 1}" for i in range(ncol)]

    def _cb(items, sel):
        c = QComboBox(); c.setStyleSheet(_combo_ss); c.setFont(font)
        c.addItems(items); c.setCurrentIndex(min(sel, len(items) - 1)); return c
    depth_c = _cb(cols, 0); kind_c = _cb(["depth to TOP", "depth to BASE", "THICKNESS"], 0)
    vp_c = _cb(cols, 1 if ncol > 1 else 0); vs_c = _cb(["(none)"] + cols, 0)
    for lab, w in (("Depth:", depth_c), ("means", kind_c), ("Vp:", vp_c), ("Vs:", vs_c)):
        l = QLabel(lab); l.setFont(font); mrow.addWidget(l); mrow.addWidget(w)
    vpvs = QDoubleSpinBox(); vpvs.setRange(1.4, 3.5); vpvs.setDecimals(2)
    vpvs.setValue(vm.DEFAULT_VPVS); vpvs.setSingleStep(0.01)
    vpvs.setStyleSheet(f"background:{_in_bg}; color:{_in_fg};")
    l = QLabel("Vp/Vs (when no Vs):"); l.setFont(font); mrow.addWidget(l); mrow.addWidget(vpvs)
    lay.addLayout(mrow)

    raw = QLabel("File numbers (first rows):  " + "  |  ".join(
        " ".join(f"{v:g}" for v in r) for r in table[:6]))
    raw.setFont(QFont("Courier", 10)); raw.setWordWrap(True)
    raw.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    lay.addWidget(raw)

    body = QHBoxLayout()
    ltbl = QTableWidget(0, 3); ltbl.setHorizontalHeaderLabels(["Top (km)", "Vp (km/s)", "Vs (km/s)"])
    ltbl.setFont(font); ltbl.verticalHeader().setVisible(False)
    body.addWidget(ltbl, 1)
    import pyqtgraph as pg
    pw = pg.PlotWidget(); pw.invertY(True); pw.setLabel('left', 'Depth', 'km')
    pw.setLabel('bottom', 'Velocity', 'km/s'); pw.addLegend()
    body.addWidget(pw, 2)
    lay.addLayout(body, 1)
    warn = QLabel(""); warn.setFont(font); warn.setWordWrap(True)
    warn.setStyleSheet("color:#ffd33d;"); lay.addWidget(warn)

    nrow = QHBoxLayout()
    l = QLabel("Save as:"); l.setFont(font); nrow.addWidget(l)
    from PySide6.QtWidgets import QLineEdit
    name_e = QLineEdit(path.split('/')[-1].rsplit('.', 1)[0]); name_e.setFont(font)
    name_e.setStyleSheet(f"background:{_in_bg}; color:{_in_fg};")
    nrow.addWidget(name_e, 1)
    save_b = QPushButton("Save model"); cancel_b = QPushButton("Cancel")
    for b in (save_b, cancel_b):
        b.setFont(font); nrow.addWidget(b)
    lay.addLayout(nrow)
    from ..analysis.feregion import fe_region, pretty
    _grn, _gname = fe_region(origin['lat'], origin['lon']) if origin else (-1, "")
    tag_ck = QCheckBox(f"Use this model for the Flinn-Engdahl region {pretty(_gname)} ({_grn}) — "
                       "it will be listed first for events there")
    tag_ck.setFont(font); tag_ck.setChecked(_grn > 0); tag_ck.setVisible(_grn > 0)
    lay.addWidget(tag_ck)
    note = QLabel("Below the deepest layer the iasp91 mantle and core are added "
                  "(TauP needs a whole Earth); at local distances the rays never reach them.")
    note.setFont(font); note.setWordWrap(True); note.setStyleSheet(f"color:{theme.get('FG_DIM')};")
    lay.addWidget(note)

    cur = {'layers': None, 'bottom': None}

    def _update(*_a):
        if map_ck.isChecked() or det is None:
            kind = ('top', 'base', 'thickness')[kind_c.currentIndex()]
            vsi = vs_c.currentIndex() - 1
            try:
                layers, bottom = vm.layers_from_table(table, depth_c.currentIndex(), kind,
                                                      vp_c.currentIndex(), vsi if vsi >= 0 else None)
            except Exception:
                layers, bottom = [], None
        else:
            layers, bottom = det['layers'], det['bottom']
        cur['layers'], cur['bottom'] = layers, bottom
        for w in (depth_c, kind_c, vp_c, vs_c):
            w.setEnabled(map_ck.isChecked() or det is None)
        ltbl.setRowCount(len(layers))
        for i, (t, vp, vs) in enumerate(layers):
            for c, v in enumerate((t, vp, vs)):
                ltbl.setItem(i, c, QTableWidgetItem("—" if v is None else f"{v:g}"))
        pw.clear()
        if layers:
            bot = bottom if bottom is not None else max(layers[-1][0] + 10.0, 60.0)
            zs, vps, vss = [], [], []
            for k, (t, vp, vs) in enumerate(layers):
                b = layers[k + 1][0] if k + 1 < len(layers) else bot
                zs += [t, b]; vps += [vp, vp]
                vss += [vs if vs else vp / vpvs.value()] * 2
            pw.plot(vps, zs, pen=pg.mkPen('#58a6ff', width=2), name='Vp')
            pw.plot(vss, zs, pen=pg.mkPen('#ff7b72', width=2), name='Vs')
        msgs = vm.check_layers(layers)
        warn.setText("  ".join(msgs))
        save_b.setEnabled(bool(layers))

    for w in (depth_c, kind_c, vp_c, vs_c):
        w.currentIndexChanged.connect(_update)
    map_ck.toggled.connect(_update)
    vpvs.valueChanged.connect(_update)
    cancel_b.clicked.connect(dlg.reject)
    out = {'name': None}

    def _save():
        name = name_e.text().strip()
        if not name:
            return
        try:
            out['name'] = vm.build_model(name, cur['layers'], cur['bottom'],
                                         vpvs.value(), source=path)
            if tag_ck.isChecked():
                vm.tag_model_regions(out['name'], [_grn])
        except Exception as e:
            warn.setText(f"Model build failed: {e}")
            return
        dlg.accept()
    save_b.clicked.connect(_save)
    _update()
    dlg.exec()
    return out['name']
