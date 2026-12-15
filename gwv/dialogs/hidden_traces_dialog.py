# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/hidden_traces_dialog.py — Data ▸ Show Hidden Traces…

With a project open, 'x' hides traces instead of deleting them (they stay
in the project, out of view and out of every tool).  This lists them with
checkboxes; Show brings the checked ones back into the viewer.
"""
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QVBoxLayout,
)
from PySide6.QtCore import Qt

from .. import state as _st
from .. import theme


def hidden_traces_dialog():
    hidden = list(_st.state.get("hidden_traces") or [])
    if not hidden:
        from ..plot.canvas import set_status
        set_status("No hidden traces.")
        return

    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle(f"Hidden Traces ({len(hidden)})")
    _panel = theme.get('BG_PANEL')
    _in_bg = theme.get('BG_INPUT')
    _in_fg = theme.fg_for(_in_bg)
    dlg.setStyleSheet(
        f"QDialog {{ background:{_panel}; }}"
        f"QLabel {{ color:{theme.get('FG_DIM')}; background:{_panel}; }}"
        f"QListWidget {{ background:{_in_bg}; color:{_in_fg}; }}"
        f"QPushButton {{ background:{_in_bg}; color:{_in_fg}; border:none; padding:4px 10px; }}"
    )
    root = QVBoxLayout(dlg)
    root.addWidget(QLabel("Hidden traces stay in the project but are left out of "
                          "every tool and export.\nCheck the ones to show again."))
    lst = QListWidget()
    for tr in hidden:
        s = tr.stats
        it = QListWidgetItem(f"{s.network}.{s.station}.{s.location}.{s.channel}   "
                             f"{s.starttime.strftime('%Y-%m-%d %H:%M:%S')} – "
                             f"{s.endtime.strftime('%H:%M:%S')}")
        it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        it.setCheckState(Qt.CheckState.Unchecked)
        it.setData(Qt.ItemDataRole.UserRole, id(tr))
        lst.addItem(it)
    lst.setMinimumSize(420, min(400, 40 + 22 * len(hidden)))
    root.addWidget(lst)

    def _set_all(state):
        for i in range(lst.count()):
            lst.item(i).setCheckState(state)

    row = QHBoxLayout()
    b_all = QPushButton("Check All"); b_all.clicked.connect(
        lambda: _set_all(Qt.CheckState.Checked))
    b_none = QPushButton("Check None"); b_none.clicked.connect(
        lambda: _set_all(Qt.CheckState.Unchecked))
    b_show = QPushButton("Show"); b_close = QPushButton("Close")
    row.addWidget(b_all); row.addWidget(b_none); row.addStretch()
    row.addWidget(b_show); row.addWidget(b_close)
    root.addLayout(row)

    def _show():
        want = {lst.item(i).data(Qt.ItemDataRole.UserRole) for i in range(lst.count())
                if lst.item(i).checkState() == Qt.CheckState.Checked}
        if not want:
            return
        from ..plot.canvas import unhide_traces
        unhide_traces([tr for tr in hidden if id(tr) in want])
        dlg.accept()

    b_show.clicked.connect(_show)
    b_close.clicked.connect(dlg.reject)
    dlg.exec()
