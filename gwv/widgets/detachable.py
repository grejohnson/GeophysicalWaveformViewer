# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
widgets/detachable.py — _DetachablePanel: tear-out / snap-back panel widget.
"""
from PySide6.QtWidgets import QWidget
from PySide6.QtCore import Qt, QTimer
from ..constants import _QWIDGETSIZE_MAX


class _DetachablePanel(QWidget):
    """
    A QWidget that can be torn out of its home layout into a floating window
    and snapped back when the floating window is closed.

    Usage:
        panel = _DetachablePanel()
        layout.addWidget(panel)
        panel.set_home(layout, index=3, fixed_w=None, fixed_h=220)
        panel.detach("Window Title", default_w=900, default_h=300)
    """
    def __init__(self):
        super().__init__()
        self._home_layout = None
        self._home_index  = 0
        self._fixed_w     = None
        self._fixed_h     = None
        self._detached    = False

    def set_home(self, layout, index, fixed_w=None, fixed_h=None):
        self._home_layout = layout
        self._home_index  = index
        self._fixed_w     = fixed_w
        self._fixed_h     = fixed_h

    def detach(self, title, default_w, default_h):
        if self._detached:
            self.activateWindow()
            self.raise_()
            return
        if self._home_layout:
            self._home_layout.removeWidget(self)
        self.setParent(None)
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setMinimumSize(200, 150)
        self.setMaximumSize(_QWIDGETSIZE_MAX, _QWIDGETSIZE_MAX)
        self.setWindowTitle(title)
        self.resize(default_w, default_h)
        self.show()
        self._detached = True

    def reattach(self):
        if not self._detached or self._home_layout is None:
            return
        self.setWindowFlags(Qt.WindowType.Widget)
        if self._fixed_w is not None:
            self.setFixedWidth(self._fixed_w)
        if self._fixed_h is not None:
            self.setFixedHeight(self._fixed_h)
        self._home_layout.insertWidget(self._home_index, self)
        self.show()
        self._detached = False
        p = self._home_layout.parentWidget()
        if p is not None:
            p.update()

    def closeEvent(self, ev):
        if self._detached:
            QTimer.singleShot(0, self.reattach)
            ev.accept()
        else:
            ev.accept()
