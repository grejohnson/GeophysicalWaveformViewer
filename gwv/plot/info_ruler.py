# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
plot/info_ruler.py — _InfoRuler widget: per-lane station info + amplitude scale.

Two columns (left INFO_W px = NET.STA.LOC.CHAN / filter / dist+baz; right
AMP_W px = vertical scale bar with 3 or 5 labeled amplitude ticks).  Row
heights are driven by the PlotWidget ViewBox's Y data-range so they stay
perfectly aligned with trace lanes regardless of window size or zoom level.
"""
from gwv.constants import dbg as _dbg
from PySide6.QtWidgets import QWidget
from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QPainter, QPen, QFont, QColor

from .. import state as _st
from .. import theme
from ..dsp import _fmt_amp


class _InfoRuler(QWidget):
    """
    Left panel replacing both the left-axis tick labels and the in-plot
    amplitude scale bars.  Two columns:
      • Left  INFO_W px  — NET.STA.LOC.CHAN / filter / dist+baz
      • Right AMP_W  px  — vertical scale bar + labeled amplitude ticks
        (3 when ≥6 lanes, 5 for ≤5 lanes; hidden entirely above 20 lanes)

    Row height is locked to the PlotWidget ViewBox via scene-coordinate
    mapping, so the rows stay perfectly aligned with the trace lanes regardless
    of window size or axis margins.
    """
    INFO_W = 120
    AMP_W  = 75

    def __init__(self, pw):
        super().__init__()
        self._pw   = pw
        self._rows = []   # list of (dmin, dmax, unit, net_sta, dist_baz, color_hex, (fmin, fmax))
        self.setFixedWidth(self.INFO_W + self.AMP_W)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        theme.bus.changed.connect(lambda _n: self.update())

    def update_lanes(self, rows):
        self._rows = rows
        self.update()

    def _vb_bounds(self):
        """Return (y_top, y_bottom) of the ViewBox in this widget's coords.
        Uses mapToGlobal/mapFromGlobal so it works for sibling widgets."""
        from PySide6.QtCore import QPoint
        try:
            vb     = self._pw.getViewBox()
            sr     = vb.sceneBoundingRect()
            top_pw = self._pw.mapFromScene(sr.topLeft()).y()
            bot_pw = self._pw.mapFromScene(sr.bottomRight()).y()
            top = self.mapFromGlobal(self._pw.mapToGlobal(QPoint(0, top_pw))).y()
            bot = self.mapFromGlobal(self._pw.mapToGlobal(QPoint(0, bot_pw))).y()
            if bot > top + 4:
                return top, bot
        except Exception as e:
            _dbg(2, f"plot.info_ruler._vb_bounds swallowed: {e}")
        return 0, self.height()

    def paintEvent(self, event):
        rows = self._rows
        p    = QPainter(self)
        p.fillRect(self.rect(), theme.qcolor("BG_CANVAS"))
        if not rows:
            p.end()
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        n              = len(rows)
        y_top, y_bot   = self._vb_bounds()
        vb_h           = max(y_bot - y_top, 1)

        # Map data-y coordinates to widget pixel-y
        try:
            y_data_min, y_data_max = self._pw.viewRange()[1]
        except Exception:
            y_data_min, y_data_max = -n, 0
        y_data_span = y_data_max - y_data_min
        if y_data_span == 0:
            y_data_span = 1

        def d2p(data_y):
            return y_top + (y_data_max - data_y) / y_data_span * vb_h

        IW     = self.INFO_W
        AW     = self.AMP_W
        bar_x  = self.width() - 4
        tick_w = 10

        font_sta  = QFont("Courier", 12); font_sta.setBold(True)
        font_dist = QFont("Courier",  9)   # same size as the filter label
        font_val  = QFont("Courier",  9)   # amp labels smaller than station font

        pen_bar  = QPen(theme.qcolor("RULER_BAR")); pen_bar.setWidth(1)
        pen_val  = QPen(theme.qcolor("FG_TEXT"))
        pen_dist = QPen(theme.qcolor("FG_DIM"))

        # Per-lane filter label (poles/causal settings are global)
        _fpoles = _st.state.get("filter_poles", 4)
        _fcausal = _st.state.get("filter_causal", False)
        def _fv(v):
            return f"{v:.3f}".rstrip('0').rstrip('.')
        _fc = "C" if _fcausal else "NC"
        def _filter_label(fmin, fmax):
            if fmin > 0 and fmax > fmin:
                return f"{_fv(fmin)}-{_fv(fmax)}Hz BP np{_fpoles} {_fc}"
            if fmin > 0 and fmax <= 0:
                return f"{_fv(fmin)}Hz HP np{_fpoles} {_fc}"
            if fmax > 0 and fmin <= 0:
                return f"{_fv(fmax)}Hz LP np{_fpoles} {_fc}"
            return ""
        font_filt = QFont("Arial", 9)
        pen_filt = QPen(QColor(*theme.rgba("RULER_FILTER_LABEL")))

        for i, (dmin, dmax, unit, net_sta, dist_baz, color_hex, flt) in enumerate(rows):
            _filter_str = _filter_label(*flt)
            offset = -(i + 1)           # data-y center of lane i
            rt = d2p(offset + 0.5)      # pixel top of lane
            rb = d2p(offset - 0.5)      # pixel bottom of lane

            # skip lanes fully outside the visible viewport
            if rb <= y_top or rt >= y_bot:
                continue

            # clip to viewport for partial lanes
            rt_c = max(rt, y_top)
            rb_c = min(rb, y_bot)
            row_h = max(rb - rt, 1)

            # ── Info text block, centered on the lane's zero line ────────────
            # Lines stack: station id / filter / dist+baz.  The whole block is
            # centered vertically on the trace mean (lane center) so each
            # lane's labels visually group with its own trace, not the next.
            third_line = "  ".join(filter(None, [dist_baz, unit]))
            lh_sta  = min(16.0, row_h / 3.0)
            lh_filt = min(13.0, row_h / 3.0) if _filter_str else 0.0
            lh_dist = min(13.0, row_h / 3.0) if third_line else 0.0
            block_h = lh_sta + lh_filt + lh_dist
            ty0     = (rt + rb) / 2.0 - block_h / 2.0

            # Station id NET.STA.LOC.CHAN.  TextDontClip: long ids overflow
            # into the gap before the amplitude labels instead of truncating.
            p.setFont(font_sta)
            p.setPen(QPen(QColor(color_hex)))
            p.drawText(QRectF(2, ty0, IW - 6, lh_sta),
                       int(Qt.AlignmentFlag.AlignLeft
                           | Qt.AlignmentFlag.AlignVCenter
                           | Qt.TextFlag.TextDontClip), net_sta)
            ty0 += lh_sta

            # Filter status
            if _filter_str:
                p.setFont(font_filt)
                p.setPen(pen_filt)
                p.drawText(QRectF(2, ty0, IW - 6, lh_filt),
                           int(Qt.AlignmentFlag.AlignLeft
                               | Qt.AlignmentFlag.AlignVCenter
                               | Qt.TextFlag.TextDontClip), _filter_str)
                ty0 += lh_filt

            if third_line:
                p.setFont(font_dist)
                p.setPen(pen_dist)
                # Left-aligned so a long baz (3-digit) overflows on the right
                # instead of clipping the distance value on the left;
                # TextDontClip lets the overflow paint past the rect edge
                # into the gap before the amplitude labels.
                p.drawText(QRectF(2, ty0, IW - 6, lh_dist),
                           int(Qt.AlignmentFlag.AlignLeft
                               | Qt.AlignmentFlag.AlignVCenter
                               | Qt.TextFlag.TextDontClip), third_line)

            # ── Amplitude scale (right AMP_W px) ─────────────────────────────
            # Beyond 20 lanes each row is too short for legible amplitude
            # labels — drop the scale bar entirely (>20, not >=20).
            if n > 20:
                continue
            top_px = int(rt_c + 4)
            bot_px = int(rb_c - 4)
            span   = max(bot_px - top_px, 1)

            p.setPen(pen_bar)
            p.drawLine(bar_x, top_px, bar_x, bot_px)

            # Label count scales with lane density:
            #   ≥6 lanes → 3 (max / middle / min)
            #   ≤5       → 5 (max / mid-high / middle / mid-low / min)
            n_ticks = 3 if n >= 6 else 5
            lbl_w = AW - tick_w - 6
            for k in range(n_ticks):
                frac  = k / (n_ticks - 1)
                ty    = top_px + int(frac * span)
                val   = dmax - frac * (dmax - dmin)
                edge  = k in (0, n_ticks - 1)
                p.setPen(pen_bar)
                p.drawLine(bar_x - (6 if edge else tick_w), ty, bar_x, ty)
                lbl = _fmt_amp(val)
                p.setPen(pen_val)
                p.setFont(font_val)
                # Edge labels sit inside the lane (below the top tick, above
                # the bottom tick) so adjacent lanes' labels never stack at
                # the boundary; interior labels center on their tick.
                if k == 0:
                    rect  = QRectF(IW, ty, lbl_w, 11)
                    align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop
                elif k == n_ticks - 1:
                    rect  = QRectF(IW, ty - 11, lbl_w, 11)
                    align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom
                else:
                    rect  = QRectF(IW, ty - 6, lbl_w, 12)
                    align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                p.drawText(rect, align, lbl)


        p.end()
