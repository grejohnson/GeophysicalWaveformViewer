# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
widgets/model_combo.py — the ONE velocity-model dropdown (Locate, Predictions,
First Motion).

Lists the built-in TauP models and every saved local model (★ = tagged for
the origin's Flinn-Engdahl region, listed first), then "Load model file…".
The list is re-read from analysis/velmodel each time the popup opens, so a
model imported in any dialog appears in all of them.  The SELECTION stays
per dialog: *state_key* (optional) remembers each dialog's last choice in
state.  First Motion adds the CRUST1.0/LITHO1.0 "at origin" choices
(include_auto=True) — they need a fixed origin, so nothing else offers them.
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox

from .. import state as _st
from ..analysis import velmodel as vm

LOAD_MODEL = "Load model file…"


class VelocityModelCombo(QComboBox):
    """QComboBox of velocity models; item data = model name.

    modelChanged(name) fires for a real model choice only — picking
    "Load model file…" runs the import dialog and then selects the new model
    (or reverts to the previous one if cancelled)."""

    modelChanged = Signal(str)

    def __init__(self, parent=None, state_key=None, include_auto=False,
                 origin_fn=None, default="iasp91"):
        super().__init__(parent)
        self._state_key = state_key
        self._include_auto = include_auto
        self._origin_fn = origin_fn        # → dict with 'lat'/'lon', or None
        self._default = default
        self._last = None                  # last real model (for Load cancel)
        self.refresh()
        self.currentIndexChanged.connect(self._on_index)

    # ── public ────────────────────────────────────────────────────────────
    def model(self):
        """Current model name (never the Load entry)."""
        d = self.currentData()
        return self._last if d == LOAD_MODEL else (d or self.currentText())

    def set_model(self, name, emit=False):
        """Select *name* if listed (refreshing the list first)."""
        self.refresh(select=name)
        if emit:
            self.modelChanged.emit(self.model())

    def refresh(self, select=None):
        """Re-read the model list; keep *select*, else the current choice,
        else the remembered one, else the default."""
        want = (select or (self.currentData() if self.count() else None)
                or (_st.state.get(self._state_key) if self._state_key else None)
                or self._default)
        if want == LOAD_MODEL:
            want = self._last or self._default
        lat = lon = None
        if self._origin_fn is not None:
            try:
                o = self._origin_fn() or {}
                lat, lon = o.get('lat'), o.get('lon')
            except Exception:
                lat = lon = None
        self.blockSignals(True)
        self.clear()
        if self._include_auto:
            for a in vm.AUTO_CHOICES:
                self.addItem(a, a)
            self.insertSeparator(self.count())
        for label, name in vm.model_choices(lat, lon):
            self.addItem(label, name)
        self.insertSeparator(self.count())
        self.addItem(LOAD_MODEL, LOAD_MODEL)
        i = self.findData(want)
        if i < 0:
            i = self.findData(self._default)
        self.setCurrentIndex(max(0, i))
        self.blockSignals(False)
        self._last = self.currentData()
        if self._state_key:
            _st.state[self._state_key] = self._last

    # ── internals ─────────────────────────────────────────────────────────
    def showPopup(self):
        self.refresh()                     # pick up models imported elsewhere
        super().showPopup()

    def _on_index(self, _i):
        if self.currentData() == LOAD_MODEL:
            from ..dialogs.first_motion_dialog import velocity_model_import_dialog
            origin = None
            if self._origin_fn is not None:
                try:
                    origin = self._origin_fn()
                except Exception:
                    origin = None
            name = velocity_model_import_dialog(self.window(), origin)
            self.refresh(select=name or self._last)
            if not name:
                return                     # cancelled — back to the old model
        self._last = self.currentData()
        if self._state_key:
            _st.state[self._state_key] = self._last
        self.modelChanged.emit(self._last)
