# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/map_dialog.py — Floating station/event map dialog (2-D).

Public entry points
-------------------
map_dialog()          Open (or raise) the floating map dialog.
update_map()          Refresh station + event markers on the open map.

All map state lives in gwv.state (_map_*).  Qt widget refs are stored
there so that update_map() / _draw_coastline() / _apply_marble_background()
can reach them without passing arguments.
"""

from gwv.constants import dbg as _dbg
import os
import json
import threading

import numpy as np

from PySide6.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QStyle, QCheckBox,
    QSizePolicy, QSplitter, QToolButton, QMenu, QDoubleSpinBox,
)
from PySide6.QtGui import QFont, QColor
from PySide6.QtCore import Qt, QRectF, QTimer, QObject, QEvent

import pyqtgraph as pg
from PySide6.QtGui import QTransform
import urllib.request

from .. import state as _st
from .. import theme
from ..constants import (
    _COAST_URL, _COAST_CACHE,
    _BORDER_URL_COUNTRIES, _BORDER_CACHE_COUNTRIES,
    _BORDER_URL_STATES, _BORDER_CACHE_STATES,
    _MAP_LAYERS,
)
from ..signals import _sigs_ref
from ..widgets.land_fill import _LandFillItem


# ── Map ViewBox with box zoom ──────────────────────────────────────────────────

class _MapViewBox(pg.ViewBox):
    """
    Map ViewBox matching the waveform canvas zoom gestures:
      middle-drag  → rubber-band box zoom to the dragged region
      middle-click → undo last zoom (steps back through view history)
      right-click  → undo last zoom (touchpad: two-finger tap)
    In Box Zoom mode (RectMode, toggled by the 🔍 header button) a plain
    left-drag draws the zoom box — touchpad-friendly.  Otherwise left-drag
    pans; wheel zoom is stock pyqtgraph.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._zoom_hist = []

    def _push_hist(self):
        self._zoom_hist.append(self.viewRange())
        if len(self._zoom_hist) > 30:
            self._zoom_hist.pop(0)

    def _undo_zoom(self):
        if self._zoom_hist:
            prev = self._zoom_hist.pop()
            self.setRange(xRange=prev[0], yRange=prev[1], padding=0)

    def mousePressEvent(self, ev):
        # Box Zoom mode: snapshot the view before the left-drag zoom so
        # right-click can undo it (mirrors the waveform canvas).
        if (self.state['mouseMode'] == pg.ViewBox.RectMode
                and ev.button() == Qt.MouseButton.LeftButton):
            self._push_hist()
        super().mousePressEvent(ev)

    def mouseClickEvent(self, ev):
        # Right-click / two-finger tap: undo last zoom (menu is disabled).
        if ev.button() == Qt.MouseButton.RightButton:
            ev.accept()
            self._undo_zoom()
            return
        super().mouseClickEvent(ev)

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() == Qt.MouseButton.MiddleButton:
            ev.accept()
            if ev.isStart():
                self._push_hist()
            if ev.isFinish():
                self.rbScaleBox.hide()
                p1 = self.mapToView(ev.buttonDownPos())
                p2 = self.mapToView(ev.pos())
                ax = QRectF(pg.Point(p1), pg.Point(p2)).normalized()
                if ax.width() > 1e-10 and ax.height() > 1e-10:
                    self.setRange(ax, padding=0)
                else:
                    # Tiny drag treated as a click — undo last zoom
                    self._zoom_hist.pop()   # snapshot pushed at isStart
                    self._undo_zoom()
            else:
                self.updateScaleBox(ev.buttonDownPos(), ev.pos())
            return
        super().mouseDragEvent(ev, axis)


def _geodetic_forward(lat, lon, az_deg, dist_deg):
    """
    Given a starting point (lat, lon) and a forward azimuth and distance
    in degrees, return the destination (lat, lon) using the spherical
    forward formula.
    """
    lat_r = np.radians(lat)
    lon_r = np.radians(lon)
    az_r  = np.radians(az_deg)
    d_r   = np.radians(dist_deg)

    dest_lat = np.arcsin(
        np.sin(lat_r) * np.cos(d_r) +
        np.cos(lat_r) * np.sin(d_r) * np.cos(az_r)
    )
    dest_lon = lon_r + np.arctan2(
        np.sin(az_r) * np.sin(d_r) * np.cos(lat_r),
        np.cos(d_r) - np.sin(lat_r) * np.sin(dest_lat)
    )
    return np.degrees(dest_lat), np.degrees(dest_lon)

# ── Coastline loader ───────────────────────────────────────────────────────────

def _load_coastline_async():
    """
    Fetch Natural Earth 110m land GeoJSON in a background thread.
    Cached at ~/.cache/gwv/ne_110m_land.geojson after first download.
    Emits _sigs.coast when segments are ready so _draw_coastline() runs on GUI thread.
    """
    if _st._map_coast_segs[0] is not None:
        return
    _st._map_coast_segs[0] = []

    def _worker():
        try:
            if os.path.exists(_COAST_CACHE):
                with open(_COAST_CACHE, 'r') as fh:
                    data = json.load(fh)
            else:
                s = _sigs_ref()
                if s:
                    s.status.emit("Fetching coastline data…")
                os.makedirs(os.path.dirname(_COAST_CACHE), exist_ok=True)
                req = urllib.request.Request(
                    _COAST_URL, headers={"User-Agent": "GWV/1.0.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read()
                with open(_COAST_CACHE, 'wb') as fh:
                    fh.write(raw)
                data = json.loads(raw)

            segs = []
            for feat in data.get('features', []):
                geom   = feat.get('geometry', {})
                gtype  = geom.get('type', '')
                coords = geom.get('coordinates', [])
                polys  = [coords] if gtype == 'Polygon' else coords
                for poly in polys:
                    for ring in poly:
                        xy = np.array(ring, dtype=np.float32)
                        if len(xy) > 1:
                            segs.append((xy[:, 0], xy[:, 1]))
                        break
            _st._map_coast_segs[0] = segs
            s = _sigs_ref()
            if s:
                s.coast.emit()
        except Exception as exc:
            print(f"Coastline load failed: {exc}")
            _st._map_coast_segs[0] = []

    threading.Thread(target=_worker, daemon=True).start()


# ── Country / state boundary loader ────────────────────────────────────────────

def _geojson_line_segs(data):
    """Extract (lons, lats) line segments from GeoJSON line/polygon features."""
    segs = []
    for feat in data.get('features', []):
        geom   = feat.get('geometry') or {}
        gtype  = geom.get('type', '')
        coords = geom.get('coordinates', [])
        if gtype == 'LineString':
            lines = [coords]
        elif gtype == 'MultiLineString':
            lines = coords
        elif gtype == 'Polygon':
            lines = coords
        elif gtype == 'MultiPolygon':
            lines = [ring for poly in coords for ring in poly]
        else:
            continue
        for line in lines:
            xy = np.array(line, dtype=np.float32)
            if len(xy) > 1:
                segs.append((xy[:, 0], xy[:, 1]))
    return segs


def _nan_join_segs(segs):
    """
    Concatenate line segments (including the ±360° longitude copies) into a
    single NaN-separated (xs, ys) pair so the whole layer draws as ONE
    PlotDataItem with connect='finite' — thousands of per-segment items make
    the map unusably slow.
    """
    xs_parts, ys_parts = [], []
    _nan = np.array([np.nan], dtype=np.float32)
    for _off in (-360.0, 0.0, 360.0):
        for xs, ys in segs:
            xs_parts.append(xs + np.float32(_off)); xs_parts.append(_nan)
            ys_parts.append(ys);                    ys_parts.append(_nan)
    if not xs_parts:
        return None
    return np.concatenate(xs_parts), np.concatenate(ys_parts)


def _load_borders_async():
    """
    Fetch Natural Earth 110m country + state/province boundary-line GeoJSON
    in a background thread.  Cached under ~/.cache/gwv/ after first download.
    Segments are NaN-joined in the worker (off the GUI thread); emits
    _sigs.coast when ready so _draw_coastline() → _draw_borders() runs on
    the GUI thread.
    """
    if _st._map_border_segs[0] is not None:
        return
    _st._map_border_segs[0] = {}

    def _worker():
        out = {}
        for key, url, cache in (
                ('countries', _BORDER_URL_COUNTRIES, _BORDER_CACHE_COUNTRIES),
                ('states',    _BORDER_URL_STATES,    _BORDER_CACHE_STATES)):
            try:
                if os.path.exists(cache):
                    with open(cache, 'r') as fh:
                        data = json.load(fh)
                else:
                    s = _sigs_ref()
                    if s:
                        s.status.emit(f"Fetching {key} boundary data…")
                    os.makedirs(os.path.dirname(cache), exist_ok=True)
                    req = urllib.request.Request(
                        url, headers={"User-Agent": "GWV/1.0.0"})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        raw = resp.read()
                    with open(cache, 'wb') as fh:
                        fh.write(raw)
                    data = json.loads(raw)
                joined = _nan_join_segs(_geojson_line_segs(data))
                if joined is not None:
                    out[key] = joined
            except Exception as exc:
                print(f"{key} boundary load failed: {exc}")
        _st._map_border_segs[0] = out
        s = _sigs_ref()
        if s:
            s.coast.emit()

    threading.Thread(target=_worker, daemon=True).start()


# ── Finer Natural Earth tiers (50m / 10m), chosen by zoom ─────────────────────
# 110m (above) is the always-present base.  Zoomed in, each layer uses the
# finest tier that actually loaded; a fetch that fails for ANY reason just
# leaves that layer unavailable for the session (no connectivity probing,
# no retries) and the next coarser one is drawn.

_NE_GEOJSON = ("https://raw.githubusercontent.com/nvkelso/"
               "natural-earth-vector/master/geojson/")
_TIER_FILES = {'coast': 'land',
               'countries': 'admin_0_boundary_lines_land',
               'states': 'admin_1_states_provinces_lines'}


def _wanted_tiers(span):
    """Finer tiers worth drawing for a view *span* degrees across, finest
    first ([] = the 110m base is enough)."""
    if span <= 15.0:
        return ['10m', '50m']
    if span <= 60.0:
        return ['50m']
    return []


def _with_bbox(segs):
    return [(xs, ys, (float(xs.min()), float(xs.max()),
                      float(ys.min()), float(ys.max()))) for xs, ys in segs]


def _load_tier_async(res):
    """Fetch (once) and parse the *res* tier in a background thread; cached
    under ~/.cache/gwv like the 110m files.  Emits _sigs.coast when done."""
    if res in _st._map_tiers:
        return
    _st._map_tiers[res] = 'loading'
    cache_dir = os.path.dirname(_COAST_CACHE)

    def _worker():
        out = {}
        for key, stem in _TIER_FILES.items():
            fname = f"ne_{res}_{stem}.geojson"
            cache = os.path.join(cache_dir, fname)
            try:
                if os.path.exists(cache):
                    with open(cache, 'r') as fh:
                        data = json.load(fh)
                else:
                    s = _sigs_ref()
                    if s:
                        s.status.emit(f"Fetching {res} map detail ({key})…")
                    req = urllib.request.Request(
                        _NE_GEOJSON + fname, headers={"User-Agent": "GWV/1.0.0"})
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        raw = resp.read()
                    data = json.loads(raw)      # validate before caching
                    os.makedirs(cache_dir, exist_ok=True)
                    tmp = cache + ".part"
                    with open(tmp, 'wb') as fh:
                        fh.write(raw)
                    os.replace(tmp, cache)      # never a half-written cache
                if key == 'coast':
                    segs = []
                    for feat in data.get('features', []):
                        geom = feat.get('geometry') or {}
                        coords = geom.get('coordinates', [])
                        polys = ([coords] if geom.get('type') == 'Polygon'
                                 else coords)
                        for poly in polys:
                            if poly:
                                xy = np.array(poly[0], dtype=np.float32)
                                if len(xy) > 1:
                                    segs.append((xy[:, 0], xy[:, 1]))
                else:
                    segs = _geojson_line_segs(data)
                if segs:
                    out[key] = _with_bbox(segs)
            except Exception as exc:
                print(f"  [MAP] {res} {key} unavailable ({exc}) — "
                      f"using the next coarser map data")
        _st._map_tiers[res] = out
        _dbg(3, f"  [MAP] tier {res} ready: {sorted(out)}")
        s = _sigs_ref()
        if s:
            s.coast.emit()

    threading.Thread(target=_worker, daemon=True).start()


def _crop_segs(segs, bbox):
    """Segments (and their ±360° copies) whose bbox meets *bbox*."""
    bx0, bx1, by0, by1 = bbox
    out = []
    for off in (-360.0, 0.0, 360.0):
        for xs, ys, (a, b, c, d) in segs:
            if b + off >= bx0 and a + off <= bx1 and d >= by0 and c <= by1:
                out.append((xs + np.float32(off), ys))
    return out


def _join_nan(segs):
    if not segs:
        return None
    nan = np.array([np.nan], dtype=np.float32)
    xs = np.concatenate([p for s in segs for p in (s[0], nan)])
    ys = np.concatenate([p for s in segs for p in (s[1], nan)])
    return xs, ys


def _update_map_tier():
    """Draw coastline / borders from the finest loaded tier the current zoom
    wants, cropped to the view; fall back layer-by-layer to coarser data
    (110m base shown when nothing finer is available)."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return
    (x0, x1), (y0, y1) = mpw.getViewBox().viewRange()
    span = max(x1 - x0, y1 - y0)
    want = _wanted_tiers(span)
    for r in want:
        _load_tier_async(r)
    picks = {}
    for key in _TIER_FILES:
        for r in want:
            t = _st._map_tiers.get(r)
            if isinstance(t, dict) and t.get(key):
                picks[key] = r
                break
    m = 0.5 * span
    bbox = (x0 - m, x1 + m, y0 - m, y1 + m)
    prev = _st._map_tier_state[0]
    if (prev is not None and prev[0] == picks
            and (not picks or (prev[1][0] <= x0 and x1 <= prev[1][1]
                               and prev[1][2] <= y0 and y1 <= prev[1][3]))):
        return   # same data, view still inside what was drawn
    _st._map_tier_state[0] = (picks, bbox)

    for it in _st._map_tier_items:
        try:
            mpw.removeItem(it)
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._update_map_tier swallowed: {e}")
    _st._map_tier_items.clear()
    # Base (110m) layers stay only where no finer tier replaces them
    fine_coast = 'coast' in picks
    for it in _st._map_coast_items:
        it.setVisible(not fine_coast)
    if _st._map_land_item[0] is not None:
        _st._map_land_item[0].setVisible(not fine_coast)
    for it in _st._map_border_items:
        it.setVisible(getattr(it, '_ne_layer', None) not in picks)
    if not picks:
        return

    coast_c = theme.get('MAP_COAST')
    if fine_coast:
        rings = _crop_segs(_st._map_tiers[picks['coast']]['coast'], bbox)
        land = _LandFillItem(rings)
        land.setZValue(-20)
        mpw.addItem(land)
        _st._map_tier_items.append(land)
        j = _join_nan(rings)
        if j is not None:
            it = mpw.plot(j[0], j[1], pen=pg.mkPen(coast_c, width=0.8),
                          connect='finite')
            it.setZValue(-10)
            _st._map_tier_items.append(it)
    pens = {'countries': pg.mkPen(coast_c, width=0.7),
            'states': pg.mkPen(theme.mix(coast_c, theme.get('BG_CANVAS'), 0.45),
                               width=0.5)}
    for key, pen in pens.items():
        if key not in picks:
            continue
        j = _join_nan(_crop_segs(_st._map_tiers[picks[key]][key], bbox))
        if j is not None:
            it = mpw.plot(j[0], j[1], pen=pen, connect='finite')
            it.setZValue(-11)
            _st._map_tier_items.append(it)
    _dbg(3, f"  [MAP] view {span:.1f}° → {picks}")


# ── Roads & places overlay (Natural Earth 10m: highways + populated places) ───
# Off by default; downloaded/cached on first use like the 10m tier.  A
# failed fetch just leaves the layer empty (no connectivity probing).
# Main map: light gray.  Inset: black (it has a light background).

_overlay_on   = [False]
_overlay_data = [None]   # None | 'loading' | {'roads': [...], 'places': [...]}
_overlay_items = []      # main-map items
_OVERLAY_FILES = {'roads': 'ne_10m_roads',
                  'places': 'ne_10m_populated_places_simple'}
_MAX_PLACE_LABELS = 120


def _load_overlay_async():
    if _overlay_data[0] is not None:
        return
    _overlay_data[0] = 'loading'
    cache_dir = os.path.dirname(_COAST_CACHE)

    def _worker():
        out = {}
        for key, stem in _OVERLAY_FILES.items():
            cache = os.path.join(cache_dir, stem + ".geojson")
            try:
                if os.path.exists(cache):
                    with open(cache, 'r') as fh:
                        data = json.load(fh)
                else:
                    s = _sigs_ref()
                    if s:
                        s.status.emit(f"Fetching map {key}…")
                    req = urllib.request.Request(
                        _NE_GEOJSON + stem + ".geojson",
                        headers={"User-Agent": "GWV/1.0.0"})
                    with urllib.request.urlopen(req, timeout=180) as resp:
                        raw = resp.read()
                    data = json.loads(raw)
                    os.makedirs(cache_dir, exist_ok=True)
                    tmp = cache + ".part"
                    with open(tmp, 'wb') as fh:
                        fh.write(raw)
                    os.replace(tmp, cache)
                feats = data.get('features', [])
                if key == 'roads':
                    segs = []
                    for f in feats:
                        pr = f.get('properties') or {}
                        if str(pr.get('type', '')).lower() == 'ferry':
                            continue
                        mz = float(pr.get('min_zoom') or 0.0)
                        for xs, ys in _geojson_line_segs({'features': [f]}):
                            segs.append((xs, ys, mz))
                    out['roads'] = [(xs, ys, (float(xs.min()), float(xs.max()),
                                              float(ys.min()), float(ys.max())), mz)
                                    for xs, ys, mz in segs]
                else:
                    pl = []
                    for f in feats:
                        pr = f.get('properties') or {}
                        c = (f.get('geometry') or {}).get('coordinates') or []
                        if len(c) >= 2 and pr.get('name'):
                            pl.append((float(c[0]), float(c[1]), str(pr['name']),
                                       float(pr.get('min_zoom') or 0.0),
                                       float(pr.get('pop_max') or 0.0)))
                    out['places'] = pl
            except Exception as exc:
                print(f"  [MAP] {key} overlay unavailable ({exc})")
        _overlay_data[0] = out
        s = _sigs_ref()
        if s:
            s.coast.emit()

    threading.Thread(target=_worker, daemon=True).start()


def _overlay_pick(x0, x1, y0, y1):
    """Roads (NaN-joined) and places to draw for a view box, thinned by
    the view's equivalent web-map zoom (Natural Earth min_zoom)."""
    data = _overlay_data[0]
    if not isinstance(data, dict):
        return None, []
    span = max(x1 - x0, y1 - y0, 1e-6)
    zoom = float(np.log2(360.0 / span)) + 1.0
    m = 0.25 * span
    roads = [(xs, ys, bb) for xs, ys, bb, mz in data.get('roads', [])
             if mz <= zoom]
    j = _join_nan(_crop_segs(roads, (x0 - m, x1 + m, y0 - m, y1 + m)))
    places = [p for p in data.get('places', [])
              if x0 <= p[0] <= x1 and y0 <= p[1] <= y1 and p[3] <= zoom]
    places.sort(key=lambda p: (p[3], -p[4]))
    return j, places[:_MAX_PLACE_LABELS]


def _draw_overlay(plot, x0, x1, y0, y1, color, sink):
    """Add road lines + place dots/labels to *plot*; items appended to *sink*."""
    j, places = _overlay_pick(x0, x1, y0, y1)
    if j is not None:
        it = pg.PlotDataItem(j[0], j[1], pen=pg.mkPen(color, width=0.7),
                             connect='finite')
        it.setZValue(-5)
        plot.addItem(it)
        sink.append(it)
    if places:
        dots = pg.ScatterPlotItem(x=[p[0] for p in places],
                                  y=[p[1] for p in places], size=3,
                                  pen=pg.mkPen(None), brush=pg.mkBrush(color))
        dots.setZValue(-4)
        plot.addItem(dots)
        sink.append(dots)
        for lon, lat, name, _mz, _pop in places:
            t = pg.TextItem(name, color=color, anchor=(0.0, 0.5))
            t.setFont(QFont("Arial", 9))
            t.setPos(lon, lat)
            t.setZValue(-4)
            plot.addItem(t)
            sink.append(t)


def _update_overlay():
    """Main-map roads & places for the current view (light gray)."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return
    for it in _overlay_items:
        try:
            mpw.removeItem(it)
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._update_overlay swallowed: {e}")
    _overlay_items.clear()
    if not _overlay_on[0]:
        return
    _load_overlay_async()
    (x0, x1), (y0, y1) = mpw.getViewBox().viewRange()
    _draw_overlay(mpw, x0, x1, y0, y1, '#b0b0b0', _overlay_items)


# ── Map layer loader ───────────────────────────────────────────────────────────

def _load_map_layer(name):
    """Download and cache the named background layer image in a background thread."""
    cfg = _MAP_LAYERS.get(name)
    if cfg is None or cfg["url"] is None:
        return
    if name in _st._map_layer_imgs:
        return

    def _worker():
        try:
            cache_path = cfg["cache"]
            if not os.path.exists(cache_path):
                s = _sigs_ref()
                if s:
                    s.status.emit(f"Fetching {name} layer…")
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                req = urllib.request.Request(
                    cfg["url"], headers={"User-Agent": "GWV/1.0.0"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                with open(cache_path, 'wb') as fh:
                    fh.write(raw)
            try:
                from PIL import Image as _PIL_Image
                img = np.array(_PIL_Image.open(cache_path).convert('RGB'))
            except ImportError:
                import matplotlib.image as _mpimg
                raw_arr = _mpimg.imread(cache_path)
                img = (raw_arr * 255).astype(np.uint8) if raw_arr.dtype != np.uint8 else raw_arr
                img = img[:, :, :3]
            _st._map_layer_imgs[name] = img
            s = _sigs_ref()
            if s:
                s.marble.emit()
        except Exception as exc:
            print(f"{name} layer load failed: {exc}")
            s = _sigs_ref()
            if s:
                s.status.emit(f"{name} layer unavailable — using Standard.")

    threading.Thread(target=_worker, daemon=True).start()


# ── Background layer ───────────────────────────────────────────────────────────

def _apply_marble_background():
    """Called on GUI thread when a layer image becomes ready or when layer changes."""
    name = _st._map_active_layer[0]
    img  = _st._map_layer_imgs.get(name)

    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return

    if _st._map_marble_item[0] is not None:
        try:
            mpw.removeItem(_st._map_marble_item[0])
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._apply_marble_background swallowed: {e}")
        _st._map_marble_item[0] = None

    if img is not None:
        H, W = img.shape[:2]
        img_pg = img[::-1, :, :].transpose(1, 0, 2).copy()
        item = pg.ImageItem(img_pg, opacity=1.0)
        t = QTransform()
        t.translate(-180.0, -90.0)
        t.scale(360.0 / W, 180.0 / H)
        item.setTransform(t)
        item.setZValue(-30)
        mpw.addItem(item)
        _st._map_marble_item[0] = item
        if _st._map_land_item[0] is not None:
            _st._map_land_item[0].setVisible(False)
    else:
        if _st._map_land_item[0] is not None:
            _st._map_land_item[0].setVisible(True)


# ── Coastline draw (2-D) ───────────────────────────────────────────────────────

def _draw_coastline():
    """Called on the GUI thread when coastline segments are ready."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return

    if _st._map_land_item[0] is not None:
        try:
            mpw.removeItem(_st._map_land_item[0])
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._draw_coastline swallowed: {e}")
        _st._map_land_item[0] = None

    segs = _st._map_coast_segs[0] or []
    if segs:
        # Triple land fill segments to cover -360°, 0°, +360°
        segs_all = []
        for _off in (-360.0, 0.0, 360.0):
            segs_all.extend([(xs + _off, ys) for xs, ys in segs])
        land = _LandFillItem(segs_all)
        land.setZValue(-20)
        mpw.addItem(land)
        _st._map_land_item[0] = land

    for item in list(_st._map_coast_items):
        try:
            mpw.removeItem(item)
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._draw_coastline swallowed: {e}")
    _st._map_coast_items.clear()

    pen = pg.mkPen(theme.get('MAP_COAST'), width=0.8)
    for _off in (-360.0, 0.0, 360.0):
        for xs, ys in segs:
            item = mpw.plot(xs + _off, ys, pen=pen)
            item.setZValue(-10)
            _st._map_coast_items.append(item)

    _draw_borders()


def _draw_borders():
    """
    Draw country and state/province boundary lines — ONE NaN-joined
    PlotDataItem per layer (dashed pens on huge polylines are slow in Qt,
    so states are a dimmer solid line instead).
    """
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return

    for item in list(_st._map_border_items):
        try:
            mpw.removeItem(item)
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._draw_borders swallowed: {e}")
    _st._map_border_items.clear()

    border_segs = _st._map_border_segs[0] or {}
    if not border_segs:
        _st._map_tier_state[0] = None
        _update_map_tier()
        _update_overlay()
        return

    coast_c = theme.get('MAP_COAST')
    dim_c   = theme.mix(coast_c, theme.get('BG_CANVAS'), 0.45)
    pens = {
        'countries': pg.mkPen(coast_c, width=0.7),
        'states':    pg.mkPen(dim_c,   width=0.5),
    }
    for key, pen in pens.items():
        joined = border_segs.get(key)
        if joined is None:
            continue
        xs, ys = joined
        item = mpw.plot(xs, ys, pen=pen, connect='finite')
        item.setZValue(-11)   # under the coastline outlines
        item._ne_layer = key
        _st._map_border_items.append(item)
    _st._map_tier_state[0] = None   # base redrawn → re-apply finer tier
    _update_map_tier()
    _update_overlay()
    if _overlay_on[0] and isinstance(_overlay_data[0], dict):
        _update_inset()     # overlay data just arrived → inset too


# ── Map floating dialog ────────────────────────────────────────────────────────

def map_dialog():
    """Open (or raise) the floating station map dialog."""
    if _st._map_dlg_ref[0] is not None:
        _st._map_dlg_ref[0].raise_()
        _st._map_dlg_ref[0].activateWindow()
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("Geophysical Waveform Viewer — Station Map")
    from ..plot.export import install_capture
    install_capture(dlg, "map")
    dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowMaximizeButtonHint)
    dlg.resize(520, 580)
    _st._map_dlg_ref[0] = dlg

    dlg_layout = QVBoxLayout(dlg)
    dlg_layout.setContentsMargins(0, 0, 0, 0)
    dlg_layout.setSpacing(0)

    # ── Header ────────────────────────────────────────────────────────────────
    # Row 1: title / readout + navigation (layer, measure, zoom).
    # Row 2: what is drawn (stations, rays, inset, labels, roads, stars).
    hdr_w = QWidget()
    hdr_l = QHBoxLayout(hdr_w)
    hdr_l.setContentsMargins(6, 2, 4, 2); hdr_l.setSpacing(6)
    hdr2_w = QWidget()
    hdr2_l = QHBoxLayout(hdr2_w)
    hdr2_l.setContentsMargins(6, 0, 4, 2); hdr2_l.setSpacing(10)

    hdr_lbl = QLabel("Map  ·  stations (▲) & event (★)  ·  'c' crosshair")
    hdr_lbl.setFont(QFont("Arial", 12))
    # Ignored horizontal policy: the labels' text widths must NOT set the
    # dialog's minimum width — a populated measure readout otherwise locks
    # the window wide and it can't be dragged narrower (screenshots).
    # When squeezed, the text clips instead.
    hdr_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    hdr_l.addWidget(hdr_lbl, stretch=1)

    assoc_cb = QCheckBox("Assoc Sta Only")
    assoc_cb.setFont(QFont("Arial", 11))
    assoc_cb.setChecked(_assoc_only[0])
    assoc_cb.setToolTip(
        "Show only stations associated with the ACTIVE origin\n"
        "(falls back to the Ref \u2605 origin when none is active;\n"
        "hides the black, non-associated stations).")

    def _on_assoc_only(checked):
        _assoc_only[0] = bool(checked)
        _update_station_spots()

    assoc_cb.toggled.connect(_on_assoc_only)
    hdr2_l.addWidget(assoc_cb)

    rays_lbl = QLabel("Rays:")
    rays_lbl.setFont(QFont("Arial", 11))
    rays_cb = QComboBox()
    rays_cb.setFont(QFont("Arial", 11))
    for _t, _v in (("Off", "off"), ("Associated", "assoc"), ("All Stations", "all")):
        rays_cb.addItem(_t, _v)
    rays_cb.setCurrentIndex(max(0, rays_cb.findData(_raypaths_mode[0])))
    rays_cb.setToolTip(
        "Great-circle ray paths from the active origin (else the Ref \u2605\n"
        "origin): to the stations ASSOCIATED with it, or to every station\n"
        "on the map — each in its station's colour.")

    def _on_rays(_i):
        _raypaths_mode[0] = rays_cb.currentData()
        _update_station_spots()

    rays_cb.currentIndexChanged.connect(_on_rays)
    _rays_row = QHBoxLayout()
    _rays_row.setSpacing(4)
    _rays_row.addWidget(rays_lbl)
    _rays_row.addWidget(rays_cb)
    hdr2_l.addLayout(_rays_row)

    # Inset: one click toggles it; the ▾ arrow opens the scale-bar menu
    # (a separate Scale combo made row 2 too wide for laptop screens).
    inset_btn = QToolButton()
    inset_btn.setText("Inset")
    inset_btn.setFont(QFont("Arial", 11))
    inset_btn.setCheckable(True)
    inset_btn.setChecked(_inset_on[0])
    inset_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
    inset_btn.setToolTip(
        "Show the bottom-left relocation inset (auto-zoomed view of the\n"
        "checked solutions and live relocation preview).  The \u25be arrow\n"
        "sets the inset's scale bar: Auto (km when zoomed in, degrees once\n"
        "it spans more than ~1000 km), km, degrees, or off.")

    def _on_inset(checked):
        _inset_on[0] = bool(checked)
        if checked:
            _update_inset()
        else:
            _clear_inset()

    inset_btn.toggled.connect(_on_inset)
    inset_menu = QMenu(inset_btn)
    scale_menu = inset_menu.addMenu("Scale bar")
    from PySide6.QtGui import QActionGroup
    _scale_grp = QActionGroup(scale_menu)
    _scale_grp.setExclusive(True)
    for _t, _v in (("Auto", "auto"), ("km", "km"), ("degrees", "deg"), ("Off", "off")):
        _a = scale_menu.addAction(_t)
        _a.setCheckable(True)
        _a.setChecked(_inset_scale_mode[0] == _v)
        _scale_grp.addAction(_a)

        def _set_scale(_c=False, v=_v):
            _inset_scale_mode[0] = v
            _draw_inset_scale()
        _a.triggered.connect(_set_scale)
    inset_btn.setMenu(inset_menu)
    hdr2_l.addWidget(inset_btn)

    lbl_cb = QCheckBox("ORID Labels")
    lbl_cb.setFont(QFont("Arial", 11))
    lbl_cb.setChecked(_sol_labels_on[0])
    lbl_cb.setToolTip("Show the solution (ORID) labels — main map and inset.")

    def _on_sol_labels(checked):
        _sol_labels_on[0] = bool(checked)
        _sync_solution_plots()

    lbl_cb.toggled.connect(_on_sol_labels)
    hdr2_l.addWidget(lbl_cb)

    roads_cb = QCheckBox("Roads && Places")   # && = literal & in Qt
    roads_cb.setFont(QFont("Arial", 11))
    roads_cb.setChecked(_overlay_on[0])
    roads_cb.setToolTip(
        "Major highways and populated-place names (Natural Earth 10m) —\n"
        "light gray on the map, black on the inset.  Labels thin out as\n"
        "you zoom out.  Downloaded once on first use and cached.")

    def _on_roads(checked):
        _overlay_on[0] = bool(checked)
        _update_overlay()
        _update_inset()

    roads_cb.toggled.connect(_on_roads)
    hdr2_l.addWidget(roads_cb)

    star_btn = QToolButton()
    star_btn.setText("★ Stars")
    star_btn.setFont(QFont("Arial", 11))
    star_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    star_btn.setToolTip("Size, fill and outline of the solution / preview\n"
                        "stars, and (Reference \u2605) of the gold reference\n"
                        "star — the same on the main map and the inset.")
    star_menu = QMenu(star_btn)

    def _star_submenu(title, key, options, style=_star_style, menu=star_menu):
        sub = menu.addMenu(title)
        from PySide6.QtGui import QActionGroup
        grp = QActionGroup(sub)
        grp.setExclusive(True)
        for name, val in options:
            a = sub.addAction(name)
            a.setCheckable(True)
            a.setChecked(style[key] == val)
            grp.addAction(a)

            def _set(_c=False, v=val):
                style[key] = v
                _update_event_star()            # the reference star
                _sync_solution_plots()          # solutions + the inset
                ps = _preview_star[0]           # the live preview star too
                if ps is not None:
                    try:
                        ps[0].setData([_star_spot(ps[1], ps[2])])
                    except RuntimeError:
                        _preview_star[0] = None
            a.triggered.connect(_set)

    _star_submenu("Size", 'size', _STAR_SIZES)
    _star_submenu("Fill color", 'fill', _STAR_FILLS)
    _star_submenu("Outline", 'outline', _STAR_OUTLINES)
    star_menu.addSeparator()
    ref_menu = star_menu.addMenu("Reference \u2605 (gold)")
    _star_submenu("Size", 'size', _STAR_SIZES, _ref_style, ref_menu)
    _star_submenu("Fill color", 'fill', _REF_FILLS, _ref_style, ref_menu)
    _star_submenu("Outline", 'outline', _REF_OUTLINES, _ref_style, ref_menu)
    star_btn.setMenu(star_menu)
    hdr2_l.addWidget(star_btn)

    layer_cb = QComboBox()
    layer_cb.addItems(list(_MAP_LAYERS.keys()))
    layer_cb.setCurrentText(_st._map_active_layer[0])
    layer_cb.setFont(QFont("Arial", 11))
    layer_cb.setFixedWidth(108)
    layer_cb.setToolTip(
        "Basemap layer.  Tiled layers download on first use and are\n"
        "cached locally; Standard is the built-in offline coastline map.")
    hdr_l.addWidget(layer_cb)

    meas_btn = QPushButton("📏")
    meas_btn.setFixedWidth(36)
    meas_btn.setFont(QFont("Arial", 12))
    meas_btn.setCheckable(True)
    meas_btn.setToolTip(
        "Measure: drag on the map to draw a great-circle ring —\n"
        "shows distance (km / deg) and forward + back azimuth.")
    hdr_l.addWidget(meas_btn)

    # ── Zoom controls ─────────────────────────────────────────────────────────
    boxzoom_btn = QPushButton("🔍")
    boxzoom_btn.setFixedWidth(36)
    boxzoom_btn.setFont(QFont("Arial", 12))
    boxzoom_btn.setCheckable(True)
    boxzoom_btn.setToolTip(
        "Box Zoom mode: left-drag (touchpad: click-drag) draws a box and\n"
        "zooms to that region.  Right-click / two-finger tap: undo zoom.\n"
        "Off: left-drag pans.  Middle-drag box-zooms in either mode.")
    hdr_l.addWidget(boxzoom_btn)

    zoom_in_btn  = QPushButton("+")
    zoom_out_btn = QPushButton("−")
    zoom_home_btn = QPushButton("⌂")
    for _zb in (zoom_in_btn, zoom_out_btn, zoom_home_btn):
        _zb.setFixedWidth(30)
    zoom_in_btn.setToolTip("Zoom in (or use the mouse wheel).")
    zoom_out_btn.setToolTip("Zoom out (or use the mouse wheel).")
    zoom_home_btn.setToolTip("Reset to the full world view.")
    hdr_l.addWidget(zoom_in_btn)
    hdr_l.addWidget(zoom_out_btn)
    hdr_l.addWidget(zoom_home_btn)
    hdr2_l.addStretch()

    # Measure-ring controls (right end of row 2, under the 📏 button):
    # editable distance / azimuth of the drawn ring + Clear.  Disabled
    # until a ring exists; dragging a ring fills them.
    def _mk_spin(lo, hi, dec, suffix, tip):
        sp = QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setDecimals(dec)
        sp.setSuffix(suffix)
        sp.setFont(QFont("Arial", 11))
        sp.setKeyboardTracking(False)        # redraw on Enter / arrows, not per digit
        sp.setToolTip(tip)
        sp.setEnabled(False)
        return sp
    ring_lbl = QLabel("Ring:")
    ring_lbl.setFont(QFont("Arial", 11))
    ring_km = _mk_spin(0.1, 20015.0, 1, " km",
                       "Distance from the ring centre (great-circle km).\n"
                       "Type a value and press Enter to redraw the ring.")
    ring_az = _mk_spin(0.0, 360.0, 1, "°",
                       "Azimuth of the measurement line from the ring centre.")
    ring_az.setWrapping(True)
    ring_clear = QPushButton("Clear")
    ring_clear.setFont(QFont("Arial", 11))
    ring_clear.setToolTip("Remove the measurement ring (same as right-click).")
    ring_clear.setEnabled(False)
    # Row 3 (right-aligned, under 📏): visible only while the measure tool
    # is on or a ring is drawn — no width cost otherwise.
    meas_row = QWidget()
    meas_row_l = QHBoxLayout(meas_row)
    meas_row_l.setContentsMargins(6, 0, 4, 2); meas_row_l.setSpacing(6)
    meas_row_l.addStretch()
    for _w in (ring_lbl, ring_km, QLabel("az"), ring_az, ring_clear):
        if isinstance(_w, QLabel):
            _w.setFont(QFont("Arial", 11))
        meas_row_l.addWidget(_w)
    meas_row.hide()

    dlg_layout.addWidget(hdr_w)
    dlg_layout.addWidget(hdr2_w)
    dlg_layout.addWidget(meas_row)

    # ── 2-D PlotWidget ────────────────────────────────────────────────────────
    map_pw = pg.PlotWidget(viewBox=_MapViewBox())
    # The app-wide useOpenGL=True viewport mis-fills large, complex filled
    # paths — the 10m land polygons came out ocean-colored from regional
    # zoom in (the raster engine draws them correctly; same fix as the PSD
    # and polarization plots).
    map_pw.useOpenGL(False)
    map_pw.setToolTip(
        "Middle-drag: box zoom to region · middle-click: undo zoom\n"
        "Left-drag: pan · wheel: zoom")
    map_pw.setMenuEnabled(False)
    map_pw.hideAxis('top')
    map_pw.hideAxis('right')
    for _ax in ('left', 'bottom'):
        map_pw.getAxis(_ax).setStyle(tickFont=QFont("Arial", 12))
    map_pw.getViewBox().setAspectLocked(True)
    map_pw.setXRange(-180, 180, padding=0)
    map_pw.setYRange(-90, 90, padding=0)
    # Finer coastline/border tiers follow the zoom — re-cropped once the
    # view settles, not on every frame of a pan/zoom
    _tier_timer = QTimer(dlg)
    _tier_timer.setSingleShot(True)
    _tier_timer.setInterval(300)
    _tier_timer.timeout.connect(_update_map_tier)
    _tier_timer.timeout.connect(_update_overlay)
    map_pw.getViewBox().sigRangeChanged.connect(lambda *_a: _tier_timer.start())

    map_sta_sc = pg.ScatterPlotItem()
    map_evt_sc = pg.ScatterPlotItem()
    map_pw.addItem(map_sta_sc)
    map_pw.addItem(map_evt_sc)
    # White space on the axis-less sides so the map doesn't bleed into the
    # widget edge; left/bottom already breathe via the lat/lon axis labels.
    map_pw.getPlotItem().setContentsMargins(0, 8, 8, 0)
    # Map + measure readout in the top pane of a vertical splitter.  The
    # Solutions pane auto-fits its rows (capped at half the dialog —
    # _fit_solutions, on resize and refresh); dragging the handle overrides
    # that until the table's contents next change.
    _map_pane = QWidget()
    _map_pane_l = QVBoxLayout(_map_pane)
    _map_pane_l.setContentsMargins(0, 0, 0, 0); _map_pane_l.setSpacing(0)
    _map_pane_l.addWidget(map_pw, stretch=1)
    _split = QSplitter(Qt.Orientation.Vertical)
    _split.setHandleWidth(6)
    _split.setChildrenCollapsible(False)
    _split.addWidget(_map_pane)
    dlg_layout.addWidget(_split, stretch=1)

    # ── Measure readout — own row between map and Solutions table ────────────
    # Lives outside the header so a long readout never sets the dialog's
    # minimum width (it clips) nor disappears at narrow widths.  Height is
    # reserved for two lines even when empty so the map doesn't resize
    # mid-drag when the first measurement text appears.
    dist_lbl = QLabel("")
    dist_lbl.setFont(QFont("Arial", 12))
    dist_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    dist_lbl.setAlignment(
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    dist_lbl.setFixedHeight(dist_lbl.fontMetrics().height() * 2 + 6)
    _map_pane_l.addWidget(dist_lbl)

    # ── Relocation inset (bottom-left, wheel-zoomable) ────────────────────────
    # Shown only while a relocation preview is active: auto-zoomed to the
    # 95% error ellipse with the original and relocated epicenters.  No
    # boundary layers — just markers + ellipse on the map background.
    # Mouse: wheel zoom only — drag is swallowed (accepted as a no-op) so
    # it neither pans the inset nor leaks through to pan the main map.
    inset_vb = pg.ViewBox(enableMouse=True, enableMenu=False)
    inset_vb.mouseDragEvent = lambda ev, axis=None: ev.accept()
    inset_vb.setAspectLocked(True)
    inset_vb.setZValue(30)
    inset_vb.hide()
    map_pw.scene().addItem(inset_vb)
    inset_vb.sigRangeChanged.connect(lambda *_: _draw_inset_scale())

    def _place_inset():
        vb_rect = map_pw.getViewBox().sceneBoundingRect()
        w = vb_rect.width() / 3.0
        h = vb_rect.height() / 3.0
        inset_vb.setGeometry(QRectF(
            vb_rect.left() + 8, vb_rect.bottom() - h - 8, w, h))

    map_pw.getViewBox().sigResized.connect(lambda *_: _place_inset())
    _place_inset()

    def _toggle_boxzoom(on):
        vb = map_pw.getViewBox()
        vb.setMouseMode(pg.ViewBox.RectMode if on else pg.ViewBox.PanMode)
        if on:
            meas_btn.setChecked(False)   # measure's left-drag would win

    boxzoom_btn.toggled.connect(_toggle_boxzoom)
    # Measure and Box Zoom both claim left-drag — keep them exclusive.
    meas_btn.toggled.connect(
        lambda on: boxzoom_btn.setChecked(False) if on else None)
    # the ring row: shown while measuring or while a ring is drawn
    meas_btn.toggled.connect(
        lambda on: meas_row.setVisible(on or ring_clear.isEnabled()))

    # ── Zoom button callbacks ─────────────────────────────────────────────────
    def _zoom_in():
        map_pw.getViewBox().scaleBy((0.7, 0.7))

    def _zoom_out():
        map_pw.getViewBox().scaleBy((1.4, 1.4))

    def _zoom_home():
        map_pw.setXRange(-180, 180, padding=0)
        map_pw.setYRange(-90, 90, padding=0)

    zoom_in_btn.clicked.connect(_zoom_in)
    zoom_out_btn.clicked.connect(_zoom_out)
    zoom_home_btn.clicked.connect(_zoom_home)

# ── Measurement tool ──────────────────────────────────────────────────────
    _meas_ring    = [None]
    _meas_center  = [None]
    _meas_az_line = [None]
    _meas_state   = [None]   # (lon0, lat0) of the drawn ring's centre

    def _ensure_meas_items():
        if _meas_ring[0] is None:
            _meas_ring[0] = pg.PlotDataItem(
                pen=pg.mkPen(theme.get('MAP_MEASURE'), width=1.5,
                             style=Qt.PenStyle.DashLine))
            _meas_ring[0].setZValue(20)
            map_pw.addItem(_meas_ring[0])
        if _meas_center[0] is None:
            _meas_center[0] = pg.ScatterPlotItem(
                size=10, brush=pg.mkBrush(theme.get('MAP_MEASURE')),
                pen=pg.mkPen(theme.get('MAP_MEASURE'), width=1))
            _meas_center[0].setZValue(21)
            map_pw.addItem(_meas_center[0])
        if _meas_az_line[0] is None:
            _meas_az_line[0] = pg.PlotDataItem(
                pen=pg.mkPen(theme.get('MAP_MEASURE'), width=1.0,
                             style=Qt.SolidLine))
            _meas_az_line[0].setZValue(20)
            map_pw.addItem(_meas_az_line[0])

    def _draw_meas_circle(lon0, lat0, lon1, lat1, sync=True):
        from obspy.geodetics.base import gps2dist_azimuth, kilometers2degrees

        lat0 = max(-89.9, min(89.9, lat0))
        lat1 = max(-89.9, min(89.9, lat1))
        lon0 = max(-180.0, min(180.0, lon0))
        lon1 = max(-180.0, min(180.0, lon1))

        try:
            dist_m, az_fwd, az_back = gps2dist_azimuth(lat0, lon0, lat1, lon1)
        except Exception:
            return

        dist_km  = dist_m / 1000.0
        dist_deg = kilometers2degrees(dist_km)

        # ── Great-circle ring ─────────────────────────────────────────────────
        n_pts    = 720
        azimuths = np.linspace(0, 360, n_pts, endpoint=False)
        ring_lats = np.zeros(n_pts)
        ring_lons = np.zeros(n_pts)

        for i, az in enumerate(azimuths):
            pt_lat, pt_lon = _geodetic_forward(lat0, lon0, az, dist_deg)
            ring_lats[i] = pt_lat
            ring_lons[i] = pt_lon

        # Unwrap longitude for continuous sequence
        ring_lons_uw = np.degrees(np.unwrap(np.radians(ring_lons)))

        # ── Mask apex artifacts ───────────────────────────────────────────────
        # At high-latitude apexes, many points cluster at the same lat but span
        # a wide lon range, creating a flat horizontal line artifact.
        # Mask out points within 3° of the apex to create a clean gap instead.
        #max_lat = np.max(ring_lats)
        #min_lat = np.min(ring_lats)
        #if max_lat > 60.0:
        #    mask = ring_lats > (max_lat - 3.0)
        #    ring_lats[mask]    = np.nan
        #    ring_lons_uw[mask] = np.nan
        #if min_lat < -60.0:
        #    mask = ring_lats < (min_lat + 3.0)
        #    ring_lats[mask]    = np.nan
        #    ring_lons_uw[mask] = np.nan

        # Don't close the ring explicitly — the first and last azimuths
        # (0° and 359.5°) give nearly identical points. Closing when the
        # unwrapped longitude has accumulated a 360° offset creates a
        # horizontal line across the map at the apex latitude.
        ring_lons_c = ring_lons_uw
        ring_lats_c = ring_lats

        # Only add ±360° copies where the ring actually crosses the antimeridian
        nan_l       = np.array([np.nan])
        lons_parts  = [ring_lons_c]
        lats_parts  = [ring_lats_c]

        if np.nanmax(ring_lons_c) > 180:
            # Ring extends east past +180° — add left copy
            lons_parts += [nan_l, ring_lons_c - 360]
            lats_parts += [nan_l, ring_lats_c]

        if np.nanmin(ring_lons_c) < -180:
            # Ring extends west past -180° — add right copy
            lons_parts += [nan_l, ring_lons_c + 360]
            lats_parts += [nan_l, ring_lats_c]

        all_lons = np.concatenate(lons_parts)
        all_lats = np.concatenate(lats_parts)

        _meas_ring[0].setData(all_lons, all_lats)
        _meas_center[0].setData([{'pos': (lon0, lat0)}])

        # ── Azimuth line — draw to measurement point ──────────────────────────
        n_arc     = 200
        arc_dists = np.linspace(0, dist_deg, n_arc)
        arc_lats  = np.zeros(n_arc)
        arc_lons  = np.zeros(n_arc)
        prev_lon  = lon0
        for i, d in enumerate(arc_dists):
            pt_lat, pt_lon = _geodetic_forward(lat0, lon0, az_fwd, d)
            while pt_lon - prev_lon > 180:
                pt_lon -= 360
            while pt_lon - prev_lon < -180:
                pt_lon += 360
            arc_lats[i] = pt_lat
            arc_lons[i] = pt_lon
            prev_lon = pt_lon

        _meas_az_line[0].setData(arc_lons, arc_lats)
        # Show both angles: forward azimuth at the drag origin AND the
        # back-azimuth at the endpoint.  They differ by more than 180°
        # wherever meridians converge, so baz-180 is NOT the forward az —
        # displaying both avoids false disagreement with the station
        # labels, which show baz at the station.
        dist_lbl.setText(
            f"{dist_km:,.0f} km  ·  {dist_deg:.2f}°\n"
            f"az {az_fwd:.1f}°  ·  baz {az_back:.1f}°")
        _meas_state[0] = (lon0, lat0)
        for w_ in (ring_km, ring_az, ring_clear):
            w_.setEnabled(True)
        if sync:                     # a drag: show its distance / azimuth
            for sp, v in ((ring_km, dist_km), (ring_az, az_fwd % 360.0)):
                sp.blockSignals(True)
                sp.setValue(v)
                sp.blockSignals(False)

    def _ring_from_spins(*_):
        """Redraw the ring around the same centre at the typed distance /
        azimuth (the boxes keep the typed values)."""
        if _meas_state[0] is None:
            return
        from obspy.geodetics.base import kilometers2degrees
        lon0, lat0 = _meas_state[0]
        lat1, lon1 = _geodetic_forward(lat0, lon0, ring_az.value(),
                                       kilometers2degrees(ring_km.value()))
        _ensure_meas_items()
        _draw_meas_circle(lon0, lat0, float(lon1), float(lat1), sync=False)

    ring_km.valueChanged.connect(_ring_from_spins)
    ring_az.valueChanged.connect(_ring_from_spins)

    vb = map_pw.getViewBox()
    _orig_drag   = vb.mouseDragEvent
    _orig_click  = vb.mouseClickEvent
    _drag_origin = [None]

    def _meas_drag(ev, axis=None):
        if not meas_btn.isChecked():
            _orig_drag(ev, axis)
            return
        if ev.button() != Qt.MouseButton.LeftButton:
            _orig_drag(ev, axis)
            return
        ev.accept()
        _ensure_meas_items()
        if ev.isStart():
            p = vb.mapSceneToView(ev.buttonDownScenePos())
            _drag_origin[0] = (p.x(), p.y())
        if _drag_origin[0] is not None:
            p = vb.mapSceneToView(ev.scenePos())
            _draw_meas_circle(
                _drag_origin[0][0], _drag_origin[0][1], p.x(), p.y())
        if ev.isFinish():
            _drag_origin[0] = None

    def _clear_meas():
        if _meas_ring[0] is not None:
            _meas_ring[0].setData([], [])
        if _meas_center[0] is not None:
            _meas_center[0].setData([])
        if _meas_az_line[0] is not None:
            _meas_az_line[0].setData([], [])
        dist_lbl.setText("")
        _meas_state[0] = None
        for w_ in (ring_km, ring_az, ring_clear):
            w_.setEnabled(False)
        meas_row.setVisible(meas_btn.isChecked())

    ring_clear.clicked.connect(_clear_meas)

    def _meas_click(ev):
        if meas_btn.isChecked() and ev.button() == Qt.MouseButton.RightButton:
            _clear_meas()
            ev.accept()
        else:
            _orig_click(ev)

    vb.mouseDragEvent  = _meas_drag
    vb.mouseClickEvent = _meas_click

    # ── Crosshair ('c' while the map window is active) ────────────────────────
    # Dialog-scoped QShortcut (WindowShortcut context) — never fires when the
    # main waveform window has focus, so it can't clash with the canvas 'c'.
    _ch_items  = [None]          # (vline, hline, label) or None
    _ch_proxy  = [None]

    def _ch_moved(event):
        if _ch_items[0] is None:
            return
        pos = event[0]
        if not vb.sceneBoundingRect().contains(pos):
            return
        mp  = vb.mapSceneToView(pos)
        lo, la = mp.x(), mp.y()
        vline, hline, lbl = _ch_items[0]
        vline.setPos(lo)
        hline.setPos(la)
        # Normalise longitude for the readout (map tiles at ±360°)
        lo_n = ((lo + 180.0) % 360.0) - 180.0
        lbl.setText(f"{la:.3f}°  {lo_n:.3f}°")
        lbl.setPos(lo, la)

    def _toggle_map_crosshair():
        if _ch_items[0] is not None:
            for it in _ch_items[0]:
                try:
                    map_pw.removeItem(it)
                except Exception as e:
                    _dbg(2, f"map crosshair remove swallowed: {e}")
            _ch_items[0] = None
            if _ch_proxy[0] is not None:
                try:
                    _ch_proxy[0].disconnect()
                except Exception as e:
                    _dbg(2, f"map crosshair proxy swallowed: {e}")
                _ch_proxy[0] = None
            return
        cpen  = pg.mkPen(theme.get('CURSOR_CROSSHAIR'), width=1,
                         style=Qt.PenStyle.DashLine)
        (x0, x1), (y0, y1) = map_pw.viewRange()
        vline = pg.InfiniteLine(pos=(x0 + x1) / 2, angle=90,
                                movable=False, pen=cpen)
        hline = pg.InfiniteLine(pos=(y0 + y1) / 2, angle=0,
                                movable=False, pen=cpen)
        lbl = pg.TextItem('', color=theme.get('CURSOR_CROSSHAIR'),
                          anchor=(-0.1, 1.1))
        lbl.setFont(QFont("Courier", 10))
        for it in (vline, hline, lbl):
            it.setZValue(23)
            map_pw.addItem(it)
        _ch_items[0] = (vline, hline, lbl)
        _ch_proxy[0] = pg.SignalProxy(
            map_pw.scene().sigMouseMoved, rateLimit=30, slot=_ch_moved)

    from PySide6.QtGui import QShortcut, QKeySequence
    QShortcut(QKeySequence('c'), dlg).activated.connect(_toggle_map_crosshair)

    # ── Layer combo ───────────────────────────────────────────────────────────
    def _on_layer_changed(name):
        _st._map_active_layer[0] = name
        _apply_marble_background()
        if name not in _st._map_layer_imgs and _MAP_LAYERS.get(name, {}).get("url"):
            _load_map_layer(name)

    layer_cb.currentTextChanged.connect(_on_layer_changed)

    # ── Solutions table (bottom, centered, shrink-wrapped) ────────────────────
    # The table is sized to its columns/rows in _refresh_solutions_table()
    # (no stretch column, no dead table canvas) and centered under the map
    # with an ~8 px gutter, matching the map's top/right margin.
    sol_tbl = QTableWidget(0, 11)
    sol_tbl.setHorizontalHeaderLabels(
        ["Lat", "Lon", "Origin time (\u00b1 s)",
         "Smaj \u00d7 Smin (km)", "Strike", "NSTA", "NDEF",
         "\u0394 \u2192 orid", "\u00b0 \u2192 orid", "Ref \u2605",
         "Flinn-Engdahl region"])
    sol_tbl.setFont(QFont("Arial", 11))
    sol_tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    sol_tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    sol_tbl.verticalHeader().setDefaultSectionSize(20)
    sol_tbl.verticalHeader().setFixedWidth(40)
    # Title the row-header (orid) column: Qt's corner button has no text
    # API, so overlay a centered label on it.
    from PySide6.QtWidgets import QAbstractButton
    _corner = sol_tbl.findChild(QAbstractButton)
    if _corner is not None:
        _corner_lbl = QLabel("ORID", _corner)
        _corner_lbl.setFont(QFont("Arial", 11))
        _corner_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _corner_l = QVBoxLayout(_corner)
        _corner_l.setContentsMargins(0, 0, 0, 0)
        _corner_l.addWidget(_corner_lbl)
    _shh = sol_tbl.horizontalHeader()
    _shh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    sol_tbl.setToolTip(
        "Event solutions from the origin table.  Check one or more to\n"
        "plot them (star + 95% ellipse + number) on the map; the inset\n"
        "zooms to cover the selection (mouse wheel zooms the inset).\n"
        "Ref ★: check one row to make it the reference (ground-truth)\n"
        "location — it plots gold and the Δ / ° columns measure from it.\n"
        "Unchecked, the lowest-orid origin is assumed.")

    shdr_lbl = QLabel("Solutions  (check = plot)")
    shdr_lbl.setFont(QFont("Arial", 12))

    sol_all_btn = QPushButton("All")
    sol_all_btn.setFont(QFont("Arial", 11))
    sol_all_btn.setToolTip("Plot every solution (check all rows).")
    sol_all_btn.clicked.connect(lambda: _set_all_solutions(True))
    sol_none_btn = QPushButton("None")
    sol_none_btn.setFont(QFont("Arial", 11))
    sol_none_btn.setToolTip("Remove all solutions from the map (uncheck all rows).")
    sol_none_btn.clicked.connect(lambda: _set_all_solutions(False))

    _shdr_row = QWidget()
    _shdr_row_l = QHBoxLayout(_shdr_row)
    _shdr_row_l.setContentsMargins(0, 0, 0, 0); _shdr_row_l.setSpacing(6)
    _shdr_row_l.addWidget(shdr_lbl)
    _shdr_row_l.addWidget(sol_all_btn)
    _shdr_row_l.addWidget(sol_none_btn)
    _shdr_row_l.addStretch()

    _sol_box = QWidget()
    _sol_box_l = QVBoxLayout(_sol_box)
    _sol_box_l.setContentsMargins(0, 0, 0, 0); _sol_box_l.setSpacing(2)
    _sol_box_l.addWidget(_shdr_row)
    _sol_box_l.addWidget(sol_tbl)

    _sol_row = QWidget()
    _sol_row_l = QHBoxLayout(_sol_row)
    _sol_row_l.setContentsMargins(8, 8, 8, 8)
    _sol_row_l.addStretch()
    _sol_row_l.addWidget(_sol_box)
    _sol_row_l.addStretch()
    _split.addWidget(_sol_row)
    _split.setStretchFactor(0, 1)   # extra height goes to the map
    _split.setStretchFactor(1, 0)
    _sol_pane[0] = (dlg, _sol_row, _shdr_row, _split)

    def _on_split_moved(*_):
        _sol_user_split[0] = True       # the drag holds until contents change
        _fit_solutions()                # scrollbar width for the new height
    _split.splitterMoved.connect(_on_split_moved)

    class _FitOnResize(QObject):
        def eventFilter(self, obj, ev):
            if ev.type() == QEvent.Type.Resize:
                _fit_solutions()
            return False
    dlg._fit_filter = _FitOnResize(dlg)     # keep a reference
    dlg.installEventFilter(dlg._fit_filter)

    # ── Theme styling (re-applied on theme toggle — dialog is a singleton) ────
    def _restyle(_name=None):
        dlg.setStyleSheet(
            f"background:{theme.get('BG_CANVAS')}; "
            f"color:{theme.get('FG_TEXT')};")
        hdr_w.setStyleSheet(f"background:{theme.get('BG_PANEL')};")
        hdr_lbl.setStyleSheet(f"color:{theme.get('FG_DIM')};")
        dist_lbl.setStyleSheet(
            f"color:{theme.get('MAP_MEASURE')}; font-family:Arial; "
            f"font-size:12pt; padding:0 6px;")
        layer_cb.setStyleSheet(
            f"QComboBox{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_TEXT')};"
            f"border:1px solid {theme.get('BORDER')};"
            f"border-radius:3px;padding:1px 6px;}}"
            f"QComboBox QAbstractItemView{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_TEXT')};"
            f"selection-background-color:{theme.get('ACCENT')};}}")
        meas_btn.setStyleSheet(
            f"QPushButton{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_DIM')};"
            f"border:1px solid {theme.get('BORDER')};"
            f"border-radius:3px;padding:2px 4px;}}"
            f"QPushButton:checked{{background:{theme.get('MAP_MEASURE_BG')};"
            f"color:{theme.get('MAP_MEASURE')};"
            f"border-color:{theme.get('MAP_MEASURE')};}}"
            f"QPushButton:hover{{background:{theme.get('BORDER')};}}")
        _bz_c = theme.get('ZOOM_MODE_ACTIVE')
        boxzoom_btn.setStyleSheet(
            f"QPushButton{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_DIM')};"
            f"border:1px solid {theme.get('BORDER')};"
            f"border-radius:3px;padding:2px 4px;}}"
            f"QPushButton:checked{{background:{_bz_c};"
            f"color:{theme.fg_for(_bz_c)};"
            f"border-color:{_bz_c};}}"
            f"QPushButton:hover{{background:{theme.get('BORDER')};}}")
        _zoom_ss = (
            f"QPushButton{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_TEXT')};"
            f"border:1px solid {theme.get('BORDER')};"
            f"border-radius:3px;padding:2px 6px;font-family:Arial;"
            f"font-size:11pt;}}"
            f"QPushButton:hover{{background:{theme.get('BORDER')};}}")
        for _zb in (zoom_in_btn, zoom_out_btn, zoom_home_btn,
                    sol_all_btn, sol_none_btn):
            _zb.setStyleSheet(_zoom_ss)
        # White surround (axes/labels margin); the ocean blue lives on the
        # ViewBox interior only.  The inset stays white — it sits over
        # water often enough that a blue background reads as "in the sea".
        map_pw.setBackground('#ffffff')
        map_pw.getViewBox().setBackgroundColor(theme.get('MAP_WATER'))
        inset_vb.setBackgroundColor('#dbdbdb')
        inset_vb.setBorder(pg.mkPen(theme.get('BORDER'), width=1))
        map_pw.setLabel('left',   'Latitude °N',
                        color='#333333', size='8pt')
        map_pw.setLabel('bottom', 'Longitude °E',
                        color='#333333', size='8pt')
        for _ax in ('left', 'bottom'):
            map_pw.getAxis(_ax).setPen(pg.mkPen('#333333'))
            map_pw.getAxis(_ax).setTextPen(pg.mkPen('#333333'))
        shdr_lbl.setStyleSheet(
            f"color:{theme.get('FG_DISABLED')}; "
            f"background:transparent;")
        sol_tbl.setStyleSheet(
            f"QTableWidget{{background:{theme.get('BG_INPUT')};"
            f"color:{theme.get('FG_TEXT')};border:none;"
            f"gridline-color:{theme.get('BORDER')};}}"
            f"QTableWidget::item{{padding:1px 3px;}}"
            f"QTableWidget::item:selected{{background:{theme.get('ACCENT')};}}"
            f"QHeaderView::section{{background:{theme.get('BG_PANEL')};"
            f"color:{theme.get('FG_DIM')};border:none;padding:1px 4px;}}"
            f"QTableCornerButton::section{{"
            f"background:{theme.get('BG_PANEL')};border:none;}}")

    _restyle()

    def _restyle_and_redraw(_name=None):
        _restyle()
        update_map()

    theme.bus.changed.connect(_restyle_and_redraw)

    # Register module-level refs
    _st._map_pw_ref[0]          = map_pw
    _st._map_inset_ref[0]       = inset_vb
    _st._map_sta_scat[0]        = map_sta_sc
    _st._map_evt_scat[0]        = map_evt_sc
    _st._map_sol_table[0]       = sol_tbl

    sol_tbl.itemChanged.connect(_on_sol_changed)
    _refresh_solutions_table()

    def _on_close():
        try:
            theme.bus.changed.disconnect(_restyle_and_redraw)
        except (RuntimeError, TypeError):
            pass
        if _ch_proxy[0] is not None:
            try:
                _ch_proxy[0].disconnect()
            except Exception:
                pass
            _ch_proxy[0] = None
        _ch_items[0] = None
        _st._map_dlg_ref[0]         = None
        _st._map_pw_ref[0]          = None
        _st._map_inset_ref[0]       = None
        _live_preview[0] = None
        _solutions.clear()
        _sol_items.clear()      # items die with the widget
        _st._map_sta_scat[0]        = None
        _st._map_evt_scat[0]        = None
        _st._map_sol_table[0]       = None
        _sol_pane[0] = None
        _st._map_coast_items.clear()
        _st._map_border_items.clear()
        _st._map_tier_items.clear()
        _st._map_tier_state[0] = None
        _overlay_items.clear()
        _st._map_text_items.clear()
        _st._map_land_item[0]       = None
        _st._map_marble_item[0]     = None

    dlg.finished.connect(lambda _: _on_close())

    dlg.show()
    update_map()


# ── Map updater ────────────────────────────────────────────────────────────────

def update_map():
    """Refresh station markers, event marker, and labels on the 2-D map."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return

    _load_coastline_async()
    _load_borders_async()
    _load_map_layer(_st._map_active_layer[0])
    if _st._map_coast_segs[0]:
        _draw_coastline()
    elif _st._map_border_segs[0]:
        _draw_borders()
    if _st._map_active_layer[0] in _st._map_layer_imgs:
        _apply_marble_background()

    _update_station_spots()

    _update_event_star()

    #mpw.autoRange(padding=0.12)


def _update_station_spots():
    """(Re)draw station triangles and name labels.  Triangles are colored
    by association with the ACTIVE origin (state['orid'] — the same source
    the waveform pick lanes highlight by) — green when the station has an
    assoc row for that orid, black when it does not — falling back to the
    Ref ★ orid when no origin is active, then to the trace palette.
    Labels match their triangle's color."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return

    for item in _st._map_text_items:
        try:
            mpw.removeItem(item)
        except Exception as e:
            _dbg(2, f"dialogs.map_dialog._update_station_spots swallowed: {e}")
    _st._map_text_items.clear()

    # Stations associated with the active origin (None = no active/ref
    # orid, keep palette coloring).
    assoc_stas = None
    ref = _seed_ref[0]
    orid = _st.state.get("orid")
    if orid is None and ref is not None:
        orid = ref.get('orid')
    db = _st._db[0]
    if db is not None and orid is not None:
        try:
            assoc_stas = {a.get('sta')
                          for a in db.get_assocs_for_orid(orid)}
            print(f"  [MAP] assoc stations for orid {orid}: "
                  f"{sorted(assoc_stas)}")
        except Exception as _e:
            print(f"  [MAP] assoc station lookup: {_e}")

    spots = []
    rays = {}                    # colour → [(lat, lon), …] for ray paths
    _palette = theme.colors()
    # One triangle + label per station position — a station with hundreds
    # of event windows was drawn (and labeled) once per trace
    _seen = set()
    for i, tr in enumerate(_st.state["unique_traces"]):
        try:
            lo = float(tr.stats.sac["stlo"])
            la = float(tr.stats.sac["stla"])
        except (AttributeError, KeyError, TypeError):
            continue
        _key = (tr.stats.network, tr.stats.station, round(la, 4), round(lo, 4))
        if _key in _seen:
            continue
        _seen.add(_key)
        color = _palette[i % len(_palette)]
        if assoc_stas is not None:
            if tr.stats.station in assoc_stas:
                tri_color = '#00a550'
            elif _assoc_only[0]:
                continue    # hide non-associated stations
            else:
                tri_color = _ink()
        else:
            tri_color = color
        # Render marker at three longitude offsets for map tiling
        for _off in (-360.0, 0.0, 360.0):
            spots.append({
                'pos':    (lo + _off, la),
                'brush':  pg.mkBrush(tri_color),
                'pen':    pg.mkPen(None),
                'symbol': 't1',
                'size':   11,
            })
        if _raypaths_mode[0] == 'all' or (
                assoc_stas is not None and tr.stats.station in assoc_stas):
            rays.setdefault(tri_color, []).append((la, lo))
        # Label only at the primary position to avoid clutter
        lbl = pg.TextItem(tr.stats.station, color=tri_color,
                          anchor=(0.5, 1.3))
        lbl.setFont(QFont("Arial", 12))
        lbl.setPos(lo, la)
        mpw.addItem(lbl)
        _st._map_text_items.append(lbl)

    if _st._map_sta_scat[0] is not None:
        _st._map_sta_scat[0].setData(spots)
    _draw_raypaths(mpw, rays)


def _great_circle(lat1, lon1, lat2, lon2, n=64):
    """(lats, lons) of n points along the great circle; longitudes
    unwrapped from lon1 so a path across the dateline stays one line."""
    p1, l1, p2, l2 = np.radians([lat1, lon1, lat2, lon2])
    d = 2 * np.arcsin(np.sqrt(np.sin((p2 - p1) / 2) ** 2
                              + np.cos(p1) * np.cos(p2) * np.sin((l2 - l1) / 2) ** 2))
    if d < 1e-9:
        return np.array([lat1, lat2]), np.array([lon1, lon2])
    f = np.linspace(0.0, 1.0, n)
    a = np.sin((1 - f) * d) / np.sin(d)
    b = np.sin(f * d) / np.sin(d)
    x = a * np.cos(p1) * np.cos(l1) + b * np.cos(p2) * np.cos(l2)
    y = a * np.cos(p1) * np.sin(l1) + b * np.cos(p2) * np.sin(l2)
    z = a * np.sin(p1) + b * np.sin(p2)
    lats = np.degrees(np.arctan2(z, np.hypot(x, y)))
    lons = np.degrees(np.unwrap(np.arctan2(y, x)))
    lons += 360.0 * np.round((lon1 - lons[0]) / 360.0)
    return lats, lons


def _draw_raypaths(mpw, rays):
    """Ray paths (great circles) origin → station when the header box is
    on: one NaN-separated line per colour, under the station markers.
    Origin = the active event, else the Ref ★ origin."""
    for it in _raypath_items:
        try:
            mpw.removeItem(it)
        except Exception:
            pass
    _raypath_items.clear()
    if _raypaths_mode[0] == 'off' or not rays:
        return
    if _st.state.get("event_lat") is not None:
        evla, evlo = float(_st.state["event_lat"]), float(_st.state["event_lon"])
    elif _seed_ref[0] is not None:
        evla, evlo = float(_seed_ref[0]['lat']), float(_seed_ref[0]['lon'])
    else:
        return
    for color, pts in rays.items():
        xs, ys = [], []
        for la, lo in pts:
            gla, glo = _great_circle(evla, evlo, la, lo)
            xs += list(glo) + [np.nan]
            ys += list(gla) + [np.nan]
        qc = QColor(color)
        qc.setAlphaF(0.55)
        it = pg.PlotDataItem(np.array(xs), np.array(ys), connect='finite',
                             pen=pg.mkPen(qc, width=1.0))
        it.setZValue(5)              # under stations (triangles) and stars
        mpw.addItem(it)
        _raypath_items.append(it)


def _update_event_star():
    """Place the gold event star at the reference (Ref ★ / lowest-orid)
    origin.  NOT state event_lat/lon when a reference exists: accepting a
    solution moves the active event, and the gold star must stay on the
    reference.  Falls back to the active event when the DB has no
    origins; hidden when neither exists."""
    if _st._map_evt_scat[0] is None:
        return
    ref = _seed_ref[0]
    if _ref_off[0]:             # user unchecked Ref ★ — no gold star
        _st._map_evt_scat[0].setData([])
        return
    if ref is not None:
        evla, evlo = float(ref['lat']), float(ref['lon'])
    elif _st.state["event_lat"] is not None:
        evla = float(_st.state["event_lat"])
        evlo = float(_st.state["event_lon"])
    else:
        _st._map_evt_scat[0].setData([])
        return
    _st._map_evt_scat[0].setData([_ref_spot(evlo + _off, evla)
                                  for _off in (-360.0, 0.0, 360.0)])


# ── Solutions table — choose which event solutions to plot ───────────────────
# Rows come from the DB origin table (joined with origerr on orid).
# Checking a row draws its star + 95% ellipse + row-number label on the
# main map (main-map zoom untouched); the inset auto-zooms to cover every
# checked solution plus the live preview.
_live_preview = [None]   # dict: lat/lon/ex/ey/a95/b95/strike/time/stime
_solutions    = []       # solution dicts (same keys + 'src' 'db'|'loc', 'key')
_sol_items    = {}       # key → main-map plot items while checked
_seed_ref     = [None]   # reference solution dict (user Ref ★ or lowest orid)
_ref_key      = [None]   # user-designated reference row key, or None (auto)
_ref_off      = [False]  # Ref ★ unchecked by the user — hide the gold star
_assoc_only   = [False]  # hide stations not associated with the active orid
_raypaths_mode = ['off']  # ray paths origin → station: 'off' | 'assoc' | 'all'
_raypath_items = []      # their plot items (one per colour)
_sol_labels_on = [True]  # ORID labels — main map and inset

# Non-reference event stars (solutions + live preview) — map ★ Stars menu.
# The gold reference star keeps its own color and full size.
_STAR_SIZES = (("Full", 27), ("Half", 14), ("Small", 9))
_STAR_FILLS = (("Theme ink", None), ("White", "#ffffff"), ("Black", "#000000"),
               ("Red", "#e53935"), ("Orange", "#fb8c00"), ("Green", "#43a047"),
               ("Cyan", "#00bcd4"), ("Blue", "#1e88e5"), ("Purple", "#8e24aa"),
               ("Magenta", "#d81b60"), ("Gray", "#9e9e9e"))
_STAR_OUTLINES = (("None", None), ("Black", "#000000"), ("White", "#ffffff"),
                  ("Gray", "#757575"), ("Navy", "#0d47a1"))
_star_style = {'size': 14, 'fill': None, 'outline': "#000000"}
# The reference (gold) star — its own ★ Stars ▸ Reference submenu.
# fill None = theme MAP_EVENT gold; outline None = same as the fill.
_REF_FILLS = (("Gold (theme)", None),) + tuple(
    f for f in _STAR_FILLS if f[1] is not None)
_REF_OUTLINES = (("Same as fill", None),) + tuple(
    o for o in _STAR_OUTLINES if o[1] is not None)
_ref_style = {'size': 27, 'fill': None, 'outline': None}
_preview_star = [None]   # (scatter, lon, lat) of the live preview star


def _star_spot(lon, lat, inset=False):
    """Scatter spot for a non-reference event star in the current ★ Stars
    style — the SAME size / fill / outline on the main map and the inset.
    'Theme ink' is the one difference: black on the light inset."""
    fill = _star_style['fill'] or ('#000000' if inset else _ink())
    out = _star_style['outline']
    return {'pos': (float(lon), float(lat)), 'brush': pg.mkBrush(fill),
            'pen': pg.mkPen(out, width=1.0) if out else pg.mkPen(None),
            'symbol': 'star', 'size': _star_style['size']}
def _ref_spot(lon, lat):
    """Scatter spot for the reference star in the ★ Stars ▸ Reference
    style — the same on the main map and the inset."""
    fill = _ref_style['fill'] or theme.get('MAP_EVENT')
    out = _ref_style['outline'] or fill
    return {'pos': (float(lon), float(lat)), 'brush': pg.mkBrush(fill),
            'pen': pg.mkPen(out, width=1.5), 'symbol': 'star',
            'size': _ref_style['size']}
_inset_on     = [True]   # show the relocation inset when there is content


def _ink():
    """Contrast color for the 'black' map markers — light in dark mode.
    The inset keeps literal black: its background is fixed light."""
    return '#e8e8e8' if theme.is_dark() else '#000000'


def _is_seed(sol):
    """True when sol is the reference row (gold star, Δ/° target)."""
    ref = _seed_ref[0]
    return ref is not None and sol.get('key') == ref.get('key')


def _ellipse_95(lat, lon, smajax, sminax, strike, conf=0.90):
    """95%-rescaled error ellipse in map degrees.

    smajax/sminax follow the CSS origerr convention — 1σ axes scaled to
    the locator confidence: axis = 1σ × sqrt(chi2.ppf(conf, 2)).  Rescale
    to a single 95% ellipse regardless of the analyst-selected confidence.
    Returns (ex_deg, ey_deg, a95_km, b95_km); (None, None, 0, 0) if the
    axes are missing/invalid."""
    try:
        smajax = float(smajax); sminax = float(sminax)
    except (TypeError, ValueError):
        return None, None, 0.0, 0.0
    if smajax <= 0 or sminax <= 0:
        return None, None, 0.0, 0.0
    from scipy.stats import chi2
    theta = np.linspace(0, 2.0 * np.pi, 200)
    ang = np.radians(float(strike) if strike is not None else 0.0)
    conf = float(conf or 0.90)
    k_conf = float(np.sqrt(chi2.ppf(conf, df=2)))
    k_95   = float(np.sqrt(chi2.ppf(0.95, df=2)))
    a95 = smajax * k_95 / k_conf
    b95 = sminax * k_95 / k_conf
    # strike = CSS azimuth of the major axis, clockwise from north:
    # major unit vector (E, N) = (sin, cos); minor = (cos, −sin).
    ex_km = (a95 * np.cos(theta) * np.sin(ang)
             + b95 * np.sin(theta) * np.cos(ang))
    ey_km = (a95 * np.cos(theta) * np.cos(ang)
             - b95 * np.sin(theta) * np.sin(ang))
    ex = ex_km / (111.195 * max(np.cos(np.radians(lat)), 0.05)) + lon
    ey = ey_km / 111.195 + lat
    return ex, ey, a95, b95


def _fmt_sol_time(t, stime):
    """'YYYY-MM-DD HH:MM:SS (±X.XX s)' or '—' when no origin time."""
    if t is None or t == 0.0:
        return "\u2014"
    try:
        from obspy import UTCDateTime
        s = UTCDateTime(float(t)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return "\u2014"
    if stime is not None and stime > 0:
        s += f"  (\u00b1{stime:.2f} s)"
    return s


def _refresh_solutions_table(check_keys=()):
    """Rebuild the solutions table: DB origins (origerr-joined) first,
    locator-added solutions after.  Check states survive by key; keys in
    check_keys come up checked."""
    tbl = _st._map_sol_table[0]
    if tbl is None:
        return
    checked = set(check_keys)
    for r in range(tbl.rowCount()):
        it = tbl.item(r, 0)
        if (it is not None and it.checkState() == Qt.CheckState.Checked
                and r < len(_solutions)):
            checked.add(_solutions[r]['key'])

    loc_rows = [s for s in _solutions if s.get('src') == 'loc']
    rows = []
    db = _st._db[0]
    if db is not None:
        try:
            errs = {e.get('orid'): e for e in db.get_all_origerr()}
            for o in db.get_origins():
                lat = float(o.get('lat', -999.0))
                lon = float(o.get('lon', -999.0))
                if not (-90.0 <= lat <= 90.0):
                    continue
                e = errs.get(o.get('orid'), {})
                ex, ey, a95, b95 = _ellipse_95(
                    lat, lon, e.get('smajax', -1.0), e.get('sminax', -1.0),
                    e.get('strike', 0.0), e.get('conf', 0.90))
                rows.append({
                    'key': f"db{o.get('orid')}", 'src': 'db',
                    'orid': o.get('orid'),
                    'label': str(o.get('orid')),
                    'lat': lat, 'lon': lon,
                    'time': float(o.get('time') or 0.0),
                    'stime': float(e.get('stime') or -1.0),
                    'strike': float(e.get('strike') if e.get('strike')
                                    is not None else -1.0),
                    'a95': a95, 'b95': b95, 'ex': ex, 'ey': ey,
                    'ndef': int(o.get('ndef') if o.get('ndef') is not None
                                else -1),
                })
        except Exception as _e:
            print(f"  [MAP] solutions table read: {_e}")
    rows.extend(loc_rows)
    _solutions[:] = rows

    # Distance / azimuth reference (gold star): the user-designated
    # Ref ★ row when set; otherwise the lowest-orid DB row (the first
    # origin imported/created, e.g. the ISC catalog location).  Ground
    # truth is analyst knowledge — the orid fallback is only a guess.
    # Falls back to the active event coordinates when the DB has no
    # origins.
    db_rows = [s for s in rows
               if s.get('src') == 'db' and s.get('orid') is not None]
    ref = next((s for s in rows if s['key'] == _ref_key[0]), None)
    if ref is None and not _ref_off[0]:
        ref = min(db_rows, key=lambda s: s['orid']) if db_rows else None
    _seed_ref[0] = ref
    print(f"  [MAP] seed ref: "
          f"{ref['key'] if ref is not None else 'none'} "
          f"(user ref: {_ref_key[0]}, "
          f"db orids: {[s['orid'] for s in db_rows]}, "
          f"loc rows: {len(loc_rows)})")
    evla = evlo = None
    if ref is not None:
        evla, evlo = ref['lat'], ref['lon']
    elif _st.state.get("event_lat") is not None:
        evla = float(_st.state["event_lat"])
        evlo = float(_st.state["event_lon"])

    # Show the reference orid in the column headers
    if ref is None:
        _ref_txt = "orid"
    elif ref.get('orid') is not None:
        _ref_txt = f"orid {ref['orid']}"
    else:
        _ref_txt = ref['label']
    tbl.horizontalHeaderItem(7).setText(f"\u0394 \u2192 {_ref_txt}")
    tbl.horizontalHeaderItem(8).setText(f"\u00b0 \u2192 {_ref_txt}")
    tbl.horizontalHeaderItem(5).setToolTip(
        "NSTA — stations with at least one defining phase (time or\n"
        "azimuth) for this origin.")
    tbl.horizontalHeaderItem(6).setToolTip(
        "NDEF — time-defining phases (assoc timedef = 'd'); for an\n"
        "origin without assoc rows, the origin's own ndef.")

    # NSTA / NDEF per origin from its assoc rows
    counts = {}
    if db is not None:
        try:
            for a in db.get_all_assoc():
                c_ = counts.setdefault(a.get('orid'), [set(), 0])
                td = (a.get('timedef') or '').strip() == 'd'
                ad = (a.get('azdef') or '').strip() == 'd'
                if td:
                    c_[1] += 1
                if td or ad:
                    c_[0].add(a.get('sta'))
        except Exception as _e:
            print(f"  [MAP] NSTA/NDEF: {_e}")

    tbl.blockSignals(True)
    tbl.setRowCount(len(rows))
    for r, s in enumerate(rows):
        ax_txt = (f"{s['a95']:.1f} \u00d7 {s['b95']:.1f}"
                  if s['a95'] > 0 else "\u2014")
        st_txt = (f"{s['strike']:.0f}\u00b0"
                  if s.get('strike', -1.0) >= 0 else "\u2014")
        d_txt = az_txt = "\u2014"
        if evla is not None and s is not ref:   # the seed row itself: "—"
            try:
                from obspy.geodetics.base import gps2dist_azimuth
                _d_m, _az, _ = gps2dist_azimuth(s['lat'], s['lon'],
                                                evla, evlo)
                d_txt  = f"{_d_m / 1000.0:.4f} km"
                az_txt = f"{_az:.0f}\u00b0"
            except Exception as _e:
                print(f"  [MAP] solution dist/az: {_e}")
        c_ = counts.get(s.get('orid'))
        nsta_txt = str(len(c_[0])) if c_ else "\u2014"
        if c_:
            ndef_txt = str(c_[1])
        elif s.get('ndef') is not None and s['ndef'] >= 0:
            ndef_txt = str(s['ndef'])      # imported origin, no assoc rows
        else:
            ndef_txt = "\u2014"
        cells = [f"{s['lat']:.4f}", f"{s['lon']:.4f}",
                 _fmt_sol_time(s.get('time'), s.get('stime')),
                 ax_txt, st_txt, nsta_txt, ndef_txt, d_txt, az_txt]
        for c, txt in enumerate(cells):
            it = QTableWidgetItem(txt)
            it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            it.setFlags(Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable)
            if c == 0:
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked
                                 if s['key'] in checked
                                 else Qt.CheckState.Unchecked)
                it.setToolTip("origin table" if s['src'] == 'db'
                              else "locator solution")
            tbl.setItem(r, c, it)
        # Ref ★ column: radio-style — exactly one row is the reference
        rit = QTableWidgetItem("")
        rit.setFlags(Qt.ItemFlag.ItemIsEnabled
                     | Qt.ItemFlag.ItemIsSelectable
                     | Qt.ItemFlag.ItemIsUserCheckable)
        rit.setCheckState(Qt.CheckState.Checked if s is ref
                          else Qt.CheckState.Unchecked)
        rit.setToolTip("Reference (ground-truth) location: gold star,\n"
                       "Δ/° target.  Uncheck to hide the gold star\n"
                       "entirely; check a row to bring it back.")
        tbl.setItem(r, 9, rit)
        from ..analysis.feregion import region_label
        fit = QTableWidgetItem(region_label(s['lat'], s['lon']) or "\u2014")
        fit.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        tbl.setItem(r, 10, fit)
    tbl.setVerticalHeaderLabels([s['label'] for s in rows])
    tbl.resizeColumnsToContents()
    _fit_solutions(refit=True)       # new contents → auto-fit again
    tbl.blockSignals(False)
    _update_event_star()
    _update_station_spots()
    _sync_solution_plots()


_sol_pane = [None]   # (dialog, solutions row, its header row, splitter)
_sol_user_split = [False]   # the user dragged the map/table handle


def _fit_solutions(refit=False):
    """Auto-fit the Solutions pane to its rows — header + every row +
    frame — capped at half the dialog height (then it scrolls); the map
    takes the rest.  Done via the splitter, so the handle still drags:
    a drag holds until the table's contents change (*refit*).  Width =
    row header + columns + frame (+ scrollbar when rows overflow), so the
    Ref ★ column is never clipped."""
    tbl, ref = _st._map_sol_table[0], _sol_pane[0]
    if tbl is None or ref is None:
        return
    dlg, row, shdr, split = ref
    try:
        H = dlg.height()
    except RuntimeError:            # dialog already destroyed
        return
    if refit:
        _sol_user_split[0] = False
    rh = tbl.verticalHeader().defaultSectionSize()
    frame = 2 * tbl.frameWidth()
    hdr = max(tbl.horizontalHeader().height(),
              tbl.horizontalHeader().sizeHint().height())
    m = row.layout().contentsMargins()
    overhead = (m.top() + m.bottom() + shdr.sizeHint().height()
                + shdr.parentWidget().layout().spacing())
    need = hdr + frame + max(tbl.rowCount(), 1) * rh
    if _sol_user_split[0]:
        shown = tbl.height()        # the user's size stands
    else:
        shown = min(need, max(hdr + frame + rh, int(0.5 * H) - overhead))
        sizes = split.sizes()
        total = sum(sizes) if sum(sizes) > 0 else H
        split.setSizes([max(1, total - shown - overhead), shown + overhead])
    sb = (tbl.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
          if need > shown else 0)
    tbl.setFixedWidth(tbl.verticalHeader().width() + frame + sb
                      + sum(tbl.columnWidth(c) for c in range(tbl.columnCount())))
    tbl.setMinimumHeight(hdr + frame + rh)       # never dragged away
    tbl.setMaximumHeight(16777215)
    tbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)


def _set_all_solutions(checked):
    """Check/uncheck every solution row's plot box in one shot (All/None
    buttons) — one redraw instead of one per row."""
    tbl = _st._map_sol_table[0]
    if tbl is None:
        return
    st_ = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
    tbl.blockSignals(True)
    for r in range(tbl.rowCount()):
        it = tbl.item(r, 0)
        if it is not None:
            it.setCheckState(st_)
    tbl.blockSignals(False)
    _sync_solution_plots()


def _checked_solutions():
    """[(label, solution_dict), …] for checked table rows.  Labels are the
    orid for DB rows, 'L#' for locator solutions not yet accepted."""
    tbl = _st._map_sol_table[0]
    if tbl is None:
        return []
    out = []
    for r in range(min(tbl.rowCount(), len(_solutions))):
        it = tbl.item(r, 0)
        if it is not None and it.checkState() == Qt.CheckState.Checked:
            out.append((_solutions[r]['label'], _solutions[r]))
    return out


def _draw_solution(sol, n):
    """Draw one solution (black star — gold MAP_EVENT star for the seed
    origin — red dashed 95% ellipse, red label) on the main map.
    n may be a combined label (e.g. '13/16') for co-located solutions,
    or None to suppress the label (already drawn by a co-located twin).
    Returns the plot items."""
    mpw = _st._map_pw_ref[0]
    col = theme.get('MAP_PREVIEW_EVENT')
    print(f"  [MAP] draw solution {sol.get('label')} key={sol.get('key')} "
          f"orid={sol.get('orid')} seed={_is_seed(sol)} "
          f"at {sol['lat']:.4f},{sol['lon']:.4f}")
    items = []
    scat = pg.ScatterPlotItem([_ref_spot(sol['lon'], sol['lat'])
                               if _is_seed(sol)
                               else _star_spot(sol['lon'], sol['lat'])])
    scat.setZValue(19)
    mpw.addItem(scat)
    items.append(scat)
    if sol['ex'] is not None:
        ell = mpw.plot(sol['ex'], sol['ey'],
                       pen=pg.mkPen(col, width=1.5,
                                    style=Qt.PenStyle.DashLine))
        ell.setZValue(18)
        items.append(ell)
    if n is not None and _sol_labels_on[0]:
        lbl = pg.TextItem(str(n), color=col, anchor=(0.5, 1.4))
        lbl.setFont(QFont("Arial", 10))
        lbl.setPos(sol['lon'], sol['lat'])
        lbl.setZValue(19)
        mpw.addItem(lbl)
        items.append(lbl)
    return items


def _sync_solution_plots():
    """Redraw checked solutions on the main map (zoom untouched) and
    re-zoom the inset to cover them plus the live preview."""
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return
    # Full undraw/redraw: row numbers can shift when the table rebuilds.
    for key in list(_sol_items):
        for it in _sol_items.pop(key):
            try:
                mpw.removeItem(it)
            except Exception:
                pass
    # Co-located solutions (e.g. autopick 'copy:N' origins) would overprint
    # their labels into unreadable glyphs ('13'+'16' reads as '18'); group
    # by position and draw one combined '13/16' label on the first of each
    # group, suppressing the twins' labels.
    checked = _checked_solutions()
    groups = {}
    for n, sol in checked:
        groups.setdefault((round(sol['lat'], 4), round(sol['lon'], 4)),
                          []).append(str(n))
    seen = set()
    for n, sol in checked:
        pos = (round(sol['lat'], 4), round(sol['lon'], 4))
        if pos in seen:
            lbl_txt = None
        else:
            seen.add(pos)
            lbl_txt = "/".join(groups[pos])
        _sol_items[sol['key']] = _draw_solution(sol, lbl_txt)
    _update_inset()


def _on_sol_changed(item):
    if item.column() == 9:      # Ref ★ — designate/clear the reference row
        r = item.row()
        if item.checkState() == Qt.CheckState.Checked:
            if r < len(_solutions):
                _ref_key[0] = _solutions[r]['key']
                _ref_off[0] = False
        else:
            # Explicit uncheck: no reference at all — hide the gold star
            # (re-check any row to bring it back).
            _ref_key[0] = None
            _ref_off[0] = True
        _refresh_solutions_table()  # re-target Δ/°, recolor stars
        return
    if item.column() != 0:
        return
    _sync_solution_plots()


def add_preview_marker(lat, lon, result=None):
    """Add a temporary relocated-origin marker + error ellipses on the map.

    Parameters
    ----------
    lat, lon : float
        Location in degrees.
    result : LocationResult or None
        If provided and smajax/sminax/strike are valid, draws the 95%
        confidence ellipse.

    Returns a list of plot items (star + ellipses) for later removal.
    """
    mpw = _st._map_pw_ref[0]
    if mpw is None:
        return None
    import pyqtgraph as pg
    from PySide6.QtCore import Qt

    items = []

    # Star marker (ink — the red is reserved for the error ellipse)
    scat = pg.ScatterPlotItem()
    scat.setData([_star_spot(lon, lat)])
    scat.setZValue(20)
    mpw.addItem(scat)
    items.append(scat)
    _preview_star[0] = (scat, float(lon), float(lat))   # ★ Stars restyles it

    # Error ellipse (if LocationResult provided) — 95%-rescaled from the
    # locator confidence (see _ellipse_95).
    ex_deg = ey_deg = None
    a95 = b95 = 0.0
    if result is not None:
        ex_deg, ey_deg, a95, b95 = _ellipse_95(
            lat, lon, result.smajax, result.sminax, result.strike,
            getattr(result, 'conf', 0.90))
    if ex_deg is not None:
        ell = mpw.plot(ex_deg, ey_deg,
                       pen=pg.mkPen(theme.get('MAP_PREVIEW_EVENT'),
                                    width=1.5,
                                    style=Qt.PenStyle.DashLine))
        ell.setZValue(19)
        items.append(ell)

    # Remember the live preview so the inset can include it on redraws
    _live_preview[0] = {
        'lat': float(lat), 'lon': float(lon),
        'ex': ex_deg, 'ey': ey_deg, 'a95': a95, 'b95': b95,
        'time': float(getattr(result, 'time', 0.0)) if result else 0.0,
        'stime': float(getattr(result, 'stime', -1.0)) if result else -1.0,
        'strike': float(getattr(result, 'strike', -1.0)) if result else -1.0,
    }

    _update_inset()

    return items


_inset_scale_mode = ['auto']   # inset scale bar: 'auto' | 'km' | 'deg' | 'off'
_inset_scale_items = []        # its plot items (bar + label)
_SCALE_AUTO_KM = 1000.0        # auto: degrees once the inset is wider than this


def _nice(x):
    """Largest 1-2-5 × 10ⁿ value not above *x*."""
    e = 10.0 ** np.floor(np.log10(x))
    return max(m * e for m in (1.0, 2.0, 5.0) if m * e <= x)


def _draw_inset_scale():
    """Scale bar in the inset's bottom-left corner, sized to ~¼ of the
    inset width: kilometres, or degrees of arc (Auto switches at
    _SCALE_AUTO_KM).  Redrawn on every inset zoom; black — the inset
    background is fixed light."""
    inset = _st._map_inset_ref[0]
    if inset is None:
        return
    for it in _inset_scale_items:
        try:
            inset.removeItem(it)
        except Exception:
            pass
    _inset_scale_items.clear()
    if _inset_scale_mode[0] == 'off' or not inset.isVisible():
        return
    (x0, x1), (y0, y1) = inset.viewRange()
    if not (x1 > x0 and y1 > y0):
        return
    coslat = max(np.cos(np.radians(0.5 * (y0 + y1))), 0.05)
    width_km = (x1 - x0) * 111.195 * coslat
    mode = _inset_scale_mode[0]
    if mode == 'auto':
        mode = 'km' if width_km <= _SCALE_AUTO_KM else 'deg'
    if mode == 'km':
        L = _nice(0.25 * width_km)
        lon_len = L / (111.195 * coslat)
        txt = f"{L:g} km"
    else:
        L = _nice(0.25 * width_km / 111.195)     # degrees of arc
        lon_len = L / coslat
        txt = f"{L:g}°"
    xa = x0 + 0.06 * (x1 - x0)
    ya = y0 + 0.08 * (y1 - y0)
    tick = 0.025 * (y1 - y0)
    pen = pg.mkPen('#000000', width=2)
    bar = pg.PlotDataItem([xa, xa, xa, xa + lon_len, xa + lon_len, xa + lon_len],
                          [ya + tick, ya - tick, ya, ya, ya - tick, ya + tick],
                          pen=pen)
    lbl = pg.TextItem(txt, color='#000000', anchor=(0.5, 1.0))
    lbl.setFont(QFont("Arial", 9))
    lbl.setPos(xa + 0.5 * lon_len, ya + tick)
    for it in (bar, lbl):
        it.setZValue(40)
        inset.addItem(it, ignoreBounds=True)
        _inset_scale_items.append(it)


def _clear_inset():
    """Empty and hide the bottom-left relocation inset."""
    inset = _st._map_inset_ref[0]
    if inset is None:
        return
    for it in list(inset.addedItems):
        inset.removeItem(it)
    _inset_scale_items.clear()
    inset.hide()


def _update_inset():
    """Draw the relocation inset: fixed auto-zoomed view covering the live
    preview (black star + red dashed 95% ellipse, plus the original
    MAP_EVENT epicenter) and every solution checked in the solutions
    table (black star + red ellipse + row-number label).  The view range
    is the bounding box of everything, padded by half the largest 95%
    major axis.  Distance/azimuth to the current origin live in the
    solutions table, not in the inset."""
    col = theme.get('MAP_PREVIEW_EVENT')

    inset = _st._map_inset_ref[0]
    if inset is None:
        return
    _clear_inset()
    if not _inset_on[0]:
        return      # inset toggled off in the map header

    lp = _live_preview[0]
    checked = _checked_solutions()
    if (lp is None or lp['ex'] is None) and not checked:
        return      # nothing worth insetting

    xs, ys = [], []
    pad_a95 = 0.0
    ref_lat = lp['lat'] if lp is not None else checked[0][1]['lat']

    def _star(la, lo, ref=False):
        """ref = the reference star; both use their ★ Stars styles, the
        same as on the main map."""
        sc = pg.ScatterPlotItem([_ref_spot(lo, la) if ref
                                 else _star_spot(lo, la, inset=True)])
        sc.setZValue(20)
        inset.addItem(sc)
        xs.append(np.array([lo])); ys.append(np.array([la]))

    def _ellipse(ex, ey):
        e = pg.PlotDataItem(ex, ey,
                            pen=pg.mkPen(col, width=1.5,
                                         style=Qt.PenStyle.DashLine))
        e.setZValue(19)
        inset.addItem(e)
        xs.append(np.asarray(ex)); ys.append(np.asarray(ey))

    # Checked solutions (labelled like the main map; seed = gold star).
    # Co-located solutions share one combined label ('13/16') — see
    # _sync_solution_plots for the overprint rationale.
    groups = {}
    for n, sol in checked:
        groups.setdefault((round(sol['lat'], 4), round(sol['lon'], 4)),
                          []).append(str(n))
    seen = set()
    for n, sol in checked:
        _star(sol['lat'], sol['lon'], ref=_is_seed(sol))
        if sol['ex'] is not None:
            _ellipse(sol['ex'], sol['ey'])
        pos = (round(sol['lat'], 4), round(sol['lon'], 4))
        if pos not in seen and _sol_labels_on[0]:
            seen.add(pos)
            nlbl = pg.TextItem("/".join(groups[pos]), color=col,
                               anchor=(0.5, 1.4))
            nlbl.setFont(QFont("Arial", 9))
            nlbl.setPos(sol['lon'], sol['lat'])
            nlbl.setZValue(20)
            inset.addItem(nlbl)
        pad_a95 = max(pad_a95, sol.get('a95', 0.0))

    # Live preview
    if lp is not None:
        pad_a95 = max(pad_a95, lp.get('a95', 0.0))
        _star(lp['lat'], lp['lon'])
        if lp['ex'] is not None:
            _ellipse(lp['ex'], lp['ey'])

    # Seed origin (gold) — always shown so the reference stays visible
    # even when its row is unchecked.  Falls back to the active event
    # coordinates when the DB holds no origins.  NOT state event_lat/lon
    # when a seed exists: accepting a solution moves the active event to
    # the new location, and the gold star must stay on the seed.
    seed = _seed_ref[0]
    if _ref_off[0]:
        pass                    # Ref ★ unchecked — no gold star anywhere
    elif seed is not None:
        if not any(_is_seed(s) for _, s in checked):
            _star(seed['lat'], seed['lon'], ref=True)
    elif _st.state.get("event_lat") is not None:
        _star(float(_st.state["event_lat"]),
              float(_st.state["event_lon"]), ref=True)

    # Fixed view: bbox of everything + half-major-axis margin
    all_x = np.concatenate(xs)
    all_y = np.concatenate(ys)
    pad_lat = 0.5 * pad_a95 / 111.195
    pad_lon = 0.5 * pad_a95 / (111.195
                               * max(np.cos(np.radians(ref_lat)), 0.05))
    if pad_lat <= 0:        # no ellipse anywhere — fall back to a small pad
        pad_lat = pad_lon = 0.1
    inset.setXRange(float(all_x.min() - pad_lon),
                    float(all_x.max() + pad_lon), padding=0)
    inset.setYRange(float(all_y.min() - pad_lat),
                    float(all_y.max() + pad_lat), padding=0)
    if _overlay_on[0]:
        _load_overlay_async()
        (ix0, ix1), (iy0, iy1) = inset.viewRange()
        _draw_overlay(inset, ix0, ix1, iy0, iy1, '#000000', [])

    inset.show()
    _draw_inset_scale()


def add_overlay_points(points, symbol='star', color=None, labels=None,
                       size=14):
    """Add a batch of overlay points (events, stations, …) to the 2-D map.

    Parameters
    ----------
    points : list of (lat, lon)
    symbol : pyqtgraph symbol ('star' events, 't1' stations, ...)
    color  : marker colour; defaults to theme MAP_PREVIEW_EVENT
    labels : optional list of str, same length as points (drawn at the
             primary longitude only)
    size   : marker size in px

    Markers are tiled at ±360° longitude like update_map().  Returns a list
    of plot items — pass it to remove_preview_marker() to clear.
    """
    mpw = _st._map_pw_ref[0]
    if mpw is None or not points:
        return None
    if color is None:
        color = theme.get('MAP_PREVIEW_EVENT')

    items = []
    spots = []
    for la, lo in points:
        for _off in (-360.0, 0.0, 360.0):
            spots.append({
                'pos':    (float(lo) + _off, float(la)),
                'brush':  pg.mkBrush(color),
                'pen':    pg.mkPen(None),
                'symbol': symbol,
                'size':   size,
            })
    scat = pg.ScatterPlotItem()
    scat.setData(spots)
    scat.setZValue(18)
    mpw.addItem(scat)
    items.append(scat)

    if labels:
        for (la, lo), txt in zip(points, labels):
            if not txt:
                continue
            lbl = pg.TextItem(str(txt), color=color, anchor=(0.5, 1.3))
            lbl.setFont(QFont("Arial", 11))
            lbl.setPos(float(lo), float(la))
            lbl.setZValue(19)
            mpw.addItem(lbl)
            items.append(lbl)
    return items


def remove_preview_marker(items):
    """Remove preview items (star + ellipse) added by add_preview_marker
    and refresh the relocation inset (checked table solutions stay; the
    inset hides only when nothing is left to show)."""
    _live_preview[0] = None
    _update_inset()
    mpw = _st._map_pw_ref[0]
    if mpw is None or items is None:
        return
    if not isinstance(items, list):
        items = [items]
    for item in items:
        try:
            mpw.removeItem(item)
        except Exception:
            pass
