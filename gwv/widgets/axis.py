# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
widgets/axis.py — Custom pyqtgraph axis and ViewBox classes.

_WheelViewBox uses lazy imports to call scroll/spectrogram functions without
creating a circular dependency with plot.canvas.
"""
import pyqtgraph as pg
from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QPainter

from .. import state as _st


class _MultiLineLeftAxis(pg.AxisItem):
    """
    Left AxisItem that renders multi-line tick labels correctly.

    PyQtGraph clips multi-line text because it uses QFontMetrics.boundingRect()
    on the whole string.  This subclass draws each line individually, centred
    on the tick position.
    """
    def generateDrawSpecs(self, p):
        axisSpec, tickSpecs, textSpecs = super().generateDrawSpecs(p)
        w  = self.width()
        fm = p.fontMetrics()
        min_h = fm.height() * 4
        new_textSpecs = []
        for rect, flags, text in textSpecs:
            new_h    = max(rect.height(), min_h)
            new_rect = QRectF(rect.left(), rect.center().y() - new_h / 2, w, new_h)
            new_textSpecs.append((new_rect, flags, text))
        return axisSpec, tickSpecs, new_textSpecs

    def drawPicture(self, p, axisSpec, tickSpecs, textSpecs):
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        pen, p1, p2 = axisSpec
        p.setPen(pen)
        p.drawLine(p1, p2)
        p.translate(0.5, 0)
        for pen, p1, p2 in tickSpecs:
            p.setPen(pen)
            p.drawLine(p1, p2)
        p.setPen(self.textPen())
        fm = p.fontMetrics()
        line_h = fm.height()
        for rect, flags, text in textSpecs:
            if '\n' in text:
                lines   = text.split('\n')
                n_lines = len(lines)
                total_h = line_h * n_lines
                cy      = rect.center().y()
                x, w    = rect.left(), rect.width()
                for k, line in enumerate(lines):
                    y     = cy - total_h / 2.0 + k * line_h
                    lrect = QRectF(x, y, w, line_h)
                    p.drawText(lrect, int(flags), line)
            else:
                p.drawText(rect, int(flags), text)


class _WheelViewBox(pg.ViewBox):
    """
    Overrides wheelEvent so scrolling over a trace lane adjusts only that
    trace's amplitude.  Left-click selects spectrogram station.

    Lane geometry: trace i is centred at y = -(i+1).
    lane_index = int(-(y + 0.5))

    Lazy imports inside methods break the canvas ↔ axis circular dependency.
    """
    def wheelEvent(self, ev, axis=None):
        delta     = ev.angleDelta().y() if hasattr(ev, 'angleDelta') else ev.delta()
        modifiers = ev.modifiers()

        if modifiers & Qt.KeyboardModifier.ControlModifier:
            pos  = self.mapToView(ev.pos())
            lane = int(-(pos.y() + 0.5))
            v      = _st.state.get("scroll_pos", 0)
            traces = _st.state["unique_traces"][v : v + _st.VISIBLE_LANES]
            if 0 <= lane < len(traces):
                from ..dsp import slot_id as _sid
                sid    = _sid(traces[lane])
                factor = 1.25 if delta > 0 else 1.0 / 1.25
                _st._trace_scales[sid] = max(
                    1e-12,
                    _st._trace_scales.get(sid, 1.0) * factor,
                )
                _st._manual_scales[sid] = (
                    _st._manual_scales.get(sid, 1.0) * factor)
                from ..plot.canvas import _update_trace_scale
                _update_trace_scale(sid)
                ev.accept()
                return

        else:
            from ..plot.canvas import scroll_traces_up, scroll_traces_down
            if delta > 0:
                scroll_traces_up()
            else:
                scroll_traces_down()
            ev.accept()
            return

        super().wheelEvent(ev, axis)

    # ── Middle-button: hold = box zoom, single click = undo zoom ─────────────

    def mouseDragEvent(self, ev, axis=None):
        # Ctrl+left-drag: rubber-band select trace lanes (additive)
        if (ev.button() == Qt.MouseButton.LeftButton
                and (ev.modifiers() & Qt.KeyboardModifier.ControlModifier)
                and not _st._in_rect_mode[0]
                and not _st._pick_mode_active[0]):
            ev.accept()
            if ev.isFinish():
                self.rbScaleBox.hide()
                p1 = self.mapToView(ev.buttonDownPos())
                p2 = self.mapToView(ev.pos())
                y0, y1 = sorted((p1.y(), p2.y()))
                from ..plot import canvas as _cv
                from ..dsp import slot_id as _sid
                from ..constants import DEBUG as _DBG
                sids = set()
                traces = _cv._visible_traces()
                for i, tr in enumerate(traces):
                    if y0 <= -(i + 1) <= y1:
                        sids.add(_sid(tr))
                if _DBG:
                    _yr = self.viewRange()[1]
                    _matched = [(i, tr.stats.station, tr.stats.channel)
                                for i, tr in enumerate(traces)
                                if y0 <= -(i + 1) <= y1]
                    print(f"  [SEL-DRAG] y0={y0:.3f} y1={y1:.3f}  "
                          f"yrange=({_yr[0]:.3f}, {_yr[1]:.3f})  "
                          f"expected=({-(_st.VISIBLE_LANES+0.5):.1f}, -0.5)  "
                          f"matched={[(i, s, c) for i, s, c in _matched]}")
                if sids:
                    _cv.set_trace_selection(
                        _st.state["selected_traces"] | sids)
            else:
                self.updateScaleBox(ev.buttonDownPos(), ev.pos())
            return

        if ev.button() == Qt.MouseButton.MiddleButton:
            ev.accept()
            if ev.isStart():
                # Snapshot current view before drag-zoom
                vr = self.viewRange()
                _st._view_history.append((vr[0][0], vr[0][1], vr[1][0], vr[1][1]))
                if len(_st._view_history) > 30:
                    _st._view_history.pop(0)
            if ev.isFinish():
                self.rbScaleBox.hide()
                p1 = self.mapToView(ev.buttonDownPos())
                p2 = self.mapToView(ev.pos())
                ax = QRectF(pg.Point(p1), pg.Point(p2)).normalized()
                if ax.width() > 1e-10 and ax.height() > 1e-10:
                    self.setRange(ax, padding=0)
                else:
                    # Tiny drag treated as a click — undo
                    if _st._view_history:
                        _st._view_history.pop()
            else:
                self.updateScaleBox(ev.buttonDownPos(), ev.pos())
            return
        super().mouseDragEvent(ev, axis)

    def mousePressEvent(self, ev):
        if _st._in_rect_mode[0] and ev.button() == Qt.MouseButton.LeftButton:
            vr = self.viewRange()
            _st._view_history.append((vr[0][0], vr[0][1], vr[1][0], vr[1][1]))
            if len(_st._view_history) > 30:
                _st._view_history.pop(0)
        super().mousePressEvent(ev)

    def mouseClickEvent(self, ev):
        # Middle single-click → undo last zoom
        if ev.button() == Qt.MouseButton.MiddleButton:
            if _st._view_history:
                x0, x1, y0, y1 = _st._view_history.pop()
                self.setXRange(x0, x1, padding=0)
                self.setYRange(y0, y1, padding=0)
            ev.accept()
            return

        if _st._in_rect_mode[0] and ev.button() == Qt.MouseButton.RightButton:
            if _st._view_history:
                x0, x1, y0, y1 = _st._view_history.pop()
                self.setXRange(x0, x1, padding=0)
                self.setYRange(y0, y1, padding=0)
            ev.accept()
            return

        if (_st._sgram_region[0] is not None and
                ev.button() == Qt.MouseButton.LeftButton and
                not (ev.modifiers() & Qt.KeyboardModifier.ControlModifier)):
            pos  = self.mapToView(ev.pos())
            lane = int(-(pos.y() + 0.5))
            from ..plot.canvas import _visible_traces
            traces = _visible_traces()
            if 0 <= lane < len(traces):
                from ..dsp import slot_id as _sid
                _st._sgram_sta[0] = _sid(traces[lane])
                from ..plot.spectrogram import _update_spectrogram
                _update_spectrogram()
                ev.accept()
                return

        # Left-click: select trace lane.
        #   Plain click  — select one trace (replaces selection)
        #   Ctrl+click   — toggle one trace in/out of selection
        #   Shift+click  — range select from anchor to clicked trace
        # Skipped in rect-zoom / pick modes; plain click is also skipped when
        # a spectrogram is up (that click selects the sgram station above).
        if (ev.button() == Qt.MouseButton.LeftButton
                and not _st._in_rect_mode[0]
                and not _st._pick_mode_active[0]):
            ctrl  = bool(ev.modifiers() & Qt.KeyboardModifier.ControlModifier)
            shift = bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if _st._sgram_region[0] is not None and not ctrl and not shift:
                super().mouseClickEvent(ev)
                return
            pos  = self.mapToView(ev.pos())
            lane = int(-(pos.y() + 0.5))
            from ..plot import canvas as _cv
            from ..constants import DEBUG as _DBG
            traces = _cv._visible_traces()
            if _DBG:
                _yr = self.viewRange()[1]
                print(f"  [SEL] click y={pos.y():.4f}  lane={lane}  "
                      f"n_vis={len(traces)}  yrange=({_yr[0]:.3f}, {_yr[1]:.3f})  "
                      f"expected=({-(_st.VISIBLE_LANES+0.5):.1f}, -0.5)")
                if 0 <= lane < len(traces):
                    print(f"  [SEL]   → {traces[lane].stats.station}.{traces[lane].stats.channel}")
            if 0 <= lane < len(traces):
                from ..dsp import slot_id as _sid
                sid = _sid(traces[lane])
                if shift and _st._sel_anchor[0] is not None:
                    # Range select: anchor to clicked lane
                    _cv.range_select_to(sid)
                elif ctrl:
                    _cv.toggle_trace_selection(sid)
                    _st._sel_anchor[0] = sid
                else:
                    _cv.set_trace_selection({sid})
                    _st._sel_anchor[0] = sid
                ev.accept()
                return
            if _st.state["selected_traces"]:
                _cv.clear_trace_selection()
                _st._sel_anchor[0] = None
                ev.accept()
                return
        super().mouseClickEvent(ev)
