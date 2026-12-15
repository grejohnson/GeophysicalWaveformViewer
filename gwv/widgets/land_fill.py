# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
widgets/land_fill.py — _LandFillItem: all Natural Earth land polygons in one draw call.
"""
import pyqtgraph as pg
from PySide6.QtGui import QPainterPath
from PySide6.QtCore import QRectF

from .. import theme


class _LandFillItem(pg.GraphicsObject):
    """
    Renders all Natural Earth land polygons as a single filled QPainterPath.
    One draw call per frame — efficient at any zoom/pan level.
    """
    def __init__(self, segs):
        super().__init__()
        path = QPainterPath()
        for lons, lats in segs:
            if len(lons) < 3:
                continue
            path.moveTo(float(lons[0]), float(lats[0]))
            for x, y in zip(lons[1:], lats[1:]):
                path.lineTo(float(x), float(y))
            path.closeSubpath()
        self._path  = path
        self._brush = pg.mkBrush(theme.get("MAP_LAND_FILL"))
        self._pen   = pg.mkPen(None)
        # Deep-zoom clip cache (see paint())
        self._clip_rect = None
        self._clip_path = None
        theme.bus.changed.connect(self._retheme)

    def _retheme(self, _n=None):
        self._brush = pg.mkBrush(theme.get("MAP_LAND_FILL"))
        self.update()

    def boundingRect(self):
        return QRectF(-180, -90, 360, 180)

    def paint(self, p, *_args):
        from PySide6.QtGui import QPainter
        path = self._path
        # Qt's raster engine overflows once vertices land beyond ~±32k
        # device pixels: at deep zooms the far-away land polygons push the
        # whole path out of range and the fill silently vanishes (land
        # turns ocean-colored).  Clip the path to a margin around the view,
        # cached with hysteresis so pans don't re-intersect every frame.
        vr = self.viewRect()
        if vr is not None and vr.isValid() and 0 < vr.width() < 45.0:
            cr = self._clip_rect
            if (cr is None or not cr.contains(vr)
                    or cr.width() > vr.width() * 8.0):
                m = vr.width()          # one view-width margin per side
                cr = vr.adjusted(-m, -m, m, m)
                clip = QPainterPath()
                clip.addRect(cr)
                self._clip_path = self._path.intersected(clip)
                self._clip_rect = cr
            path = self._clip_path
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setBrush(self._brush)
        p.setPen(self._pen)
        p.drawPath(path)
