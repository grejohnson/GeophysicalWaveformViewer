# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
plot/export.py — High-resolution screen capture (PNG) of any widget.

Public API:
  save_hires_png(widget, name)   render widget at N x screen res, save PNG
  install_capture(widget, name)  bind Ctrl+Shift+S on a widget/dialog
  get_scale() / set_scale(n)     capture scale factor (persisted to disk)
"""
from gwv.constants import dbg as _dbg
import os
import json
import time

from PySide6.QtCore import Qt, QSize, QPoint, QRectF
from PySide6.QtGui import QImage, QPainter, QPen, QShortcut, QKeySequence
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget

_SCALE_FILE = os.path.expanduser("~/.config/gwv/capture.json")
_DPI = 300                      # DPI metadata stamped into the PNG
SCALES = (2, 4, 6, 8)
# Curves are drawn on screen with thin pens (0.7 px) that OpenGL clamps
# to ~1 solid pixel.  The raster capture path honors the true sub-pixel
# width + antialiasing, which comes out faint — clamp up to print weight.
LINE_WEIGHTS = (0.7, 1.0, 1.5, 3.0, 5.0, 7.0, 10.0)
_scale = [4]                    # default 4x
_line_weight = [1.5]            # default 1.5 px


def _save_settings():
    try:
        os.makedirs(os.path.dirname(_SCALE_FILE), exist_ok=True)
        with open(_SCALE_FILE, "w") as f:
            json.dump({"scale": _scale[0],
                       "line_weight": _line_weight[0]}, f)
    except Exception as e:
        _dbg(1, f"export._save_settings swallowed: {e}")


def init_capture_scale():
    """Load persisted capture settings.  Call once during app startup."""
    try:
        if os.path.exists(_SCALE_FILE):
            with open(_SCALE_FILE) as f:
                cfg = json.load(f)
            s = int(cfg.get("scale", 4))
            if s in SCALES:
                _scale[0] = s
            lw = float(cfg.get("line_weight", 1.5))
            if lw in LINE_WEIGHTS:
                _line_weight[0] = lw
    except Exception as e:
        _dbg(1, f"export.init_capture_scale swallowed: {e}")


def get_scale():
    return _scale[0]


def set_scale(s):
    _scale[0] = int(s)
    _save_settings()


def get_line_weight():
    return _line_weight[0]


def set_line_weight(w):
    _line_weight[0] = float(w)
    _save_settings()


def save_hires_png(widget, name="capture"):
    """Render *widget* into a QImage at get_scale()x resolution and save.

    QWidget.render() re-draws vector content (lines, text, axes) at the
    scaled device-pixel-ratio, so output is crisp — not an upscaled
    screenshot.  Image-based layers (spectrogram/FK ImageItems, map
    tiles) upscale from their data resolution.
    """
    scale = _scale[0]
    default = os.path.join(
        os.path.expanduser("~/Desktop"),
        f"gwv_{name}_{time.strftime('%Y%m%d_%H%M%S')}.png")
    path, _ = QFileDialog.getSaveFileName(
        widget, f"Save {scale}x Screen Capture", default,
        "PNG Image (*.png)")
    if not path:
        return
    # OpenGL viewports (pg.setConfigOptions(useOpenGL=True)) paint
    # straight to the GPU framebuffer and come out blank through
    # QWidget.render().  Do NOT toggle useOpenGL() here: swapping the
    # viewport destroys the GL context while PlotCurveItems hold cached
    # OpenGLState tied to it, which permanently breaks trace rendering.
    # Instead, render the widget normally and then paint each GL view's
    # QGraphicsScene directly (scene.render() takes the raster path).
    import pyqtgraph as pg
    from PySide6.QtOpenGLWidgets import QOpenGLWidget
    all_views = list(widget.findChildren(pg.GraphicsView))
    if isinstance(widget, pg.GraphicsView):
        all_views.append(widget)
    gl_views = [v for v in all_views
                if isinstance(v.viewport(), QOpenGLWidget)]
    # If the waveform canvas is part of this capture, temporarily re-supply
    # its curves at scale-x the decimation budget so traces aren't rendered
    # from the coarse on-screen min/max envelope (jagged when zoomed).
    # MUST run before the pen adjustments below: PlotDataItem.setData()
    # re-pushes the item's own pen onto its child PlotCurveItem, which
    # would stomp the scaled pens.
    saved_curves = []
    trace_curves = set()
    try:
        from gwv import state as _st
        from gwv.plot import canvas as _canvas
        pw = _st.state.get("canvas")
        if pw is not None and (pw is widget or widget.isAncestorOf(pw)):
            saved_curves = _canvas.boost_capture_resolution(scale)
            for item in (_st.state.get("lines") or {}).values():
                if item is not None and hasattr(item, "curve"):
                    trace_curves.add(item.curve)
    except Exception as e:
        _dbg(1, f"export.save_hires_png resolution boost swallowed: {e}")
    # Pen adjustments for the raster capture path:
    #  1. pyqtgraph pens are COSMETIC: they paint at a fixed width in
    #     DEVICE pixels, ignoring both the painter transform and the
    #     image's devicePixelRatio.  The capture has scale-x device
    #     pixels, so an unscaled cosmetic pen renders 1/scale as heavy
    #     as on screen — multiply cosmetic widths by the capture scale.
    #  2. Waveform trace curves ONLY are additionally clamped up to the
    #     configured Line Weight so they come out at print weight.
    #     Other curve items (pick lines, ellipses, markers) keep their
    #     on-screen weight — clamping those inflated already-thick pick
    #     pens into solid bars at large Line Weight settings.
    # Applies to EVERY pyqtgraph view in the capture (GL and raster alike):
    # both render paths land in a device-pixel image where unscaled
    # cosmetic pens come out 1/scale thin, with dash patterns (which
    # scale with pen width) shrunk to near-solid hairlines.
    min_pen = _line_weight[0]
    saved_pens = []
    seen_scenes = set()
    for v in all_views:
        scn = v.scene()
        if scn is None or scn in seen_scenes:
            continue
        seen_scenes.add(scn)
        for it in scn.items():
            if not isinstance(it, pg.PlotCurveItem):
                continue
            pen = it.opts.get("pen")
            if not isinstance(pen, QPen) or pen.widthF() <= 0:
                continue
            w = pen.widthF()
            if it in trace_curves:
                w = max(w, min_pen)
            if pen.isCosmetic():
                w *= scale
            if w != pen.widthF():
                # Save the ORIGINAL pen object, not a QPen copy: under the
                # OpenGL viewport, restoring an equal-valued copy after a
                # thick-pen excursion leaves curves rendering wider/fainter
                # (see canvas._default_pen).
                saved_pens.append((it, pen))
                thick = QPen(pen)
                thick.setWidthF(w)
                it.setPen(thick)
    try:
        size = widget.size()
        img = QImage(QSize(size.width() * scale, size.height() * scale),
                     QImage.Format_ARGB32)
        img.setDevicePixelRatio(scale)
        img.fill(Qt.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        # Call the QWidget base implementation explicitly:
        # pg.GraphicsView overrides render() with the QGraphicsView
        # scene-render signature, which is not what we want here.
        QWidget.render(widget, painter, QPoint())
        # Overlay each GL view's scene content at its on-screen position
        for v in gl_views:
            if not v.isVisible():
                continue
            vp = v.viewport()
            tl = vp.mapTo(widget, QPoint(0, 0))
            target = QRectF(tl.x(), tl.y(), vp.width(), vp.height())
            source = v.mapToScene(vp.rect()).boundingRect()
            painter.save()
            painter.setClipRect(target)
            painter.fillRect(target, v.backgroundBrush())
            v.scene().render(painter, target, source,
                             Qt.IgnoreAspectRatio)
            painter.restore()
        painter.end()
        # 300 dpi metadata (dots per metre)
        img.setDotsPerMeterX(int(_DPI / 0.0254))
        img.setDotsPerMeterY(int(_DPI / 0.0254))
        img.save(path, "PNG")
        _dbg(1, f"export.save_hires_png wrote {path} "
                f"({img.width()}x{img.height()} px @ {scale}x)")
    except Exception as e:
        _dbg(1, f"export.save_hires_png swallowed: {e}")
    finally:
        for it, pen in saved_pens:
            try:
                it.setPen(pen)
            except Exception as e:
                _dbg(1, f"export.save_hires_png pen restore swallowed: {e}")
        if saved_curves:
            try:
                _canvas.restore_capture_resolution(saved_curves)
            except Exception as e:
                _dbg(1, f"export.save_hires_png curve restore swallowed: {e}")


def install_capture(widget, name="capture"):
    """Tag *widget* with a capture name used in the saved filename.

    The actual Ctrl+Shift+S binding is a single application-wide
    shortcut (install_app_capture) that captures the active window —
    this avoids ambiguous-shortcut conflicts between the main window,
    dialogs, and detachable panels.
    """
    widget.setProperty("gwv_capture_name", name)


def _capture_active_window():
    w = QApplication.activeWindow()
    if w is None:
        return
    save_hires_png(w, w.property("gwv_capture_name") or "capture")


def install_app_capture(parent):
    """Bind Ctrl+Shift+S app-wide.  Call once with the main window."""
    sc = QShortcut(QKeySequence("Ctrl+Shift+S"), parent)
    sc.setContext(Qt.ApplicationShortcut)
    sc.activated.connect(_capture_active_window)
    return sc
