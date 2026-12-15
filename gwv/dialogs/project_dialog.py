# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
dialogs/project_dialog.py — New / Open / Save / Close project dialogs.
"""

from gwv.constants import dbg as _dbg
import os
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QVBoxLayout, QHBoxLayout,
    QFormLayout, QLineEdit, QPushButton, QFileDialog,
    QMessageBox, QFrame,
)

from .. import state as _st
from .. import theme
from ..plot.canvas import set_status


def _qss():
    """Dialog stylesheet, built at open time from the active theme."""
    return f"""
QDialog, QFrame {{
    background: {theme.get('BG_CANVAS')};
    color: {theme.get('FG_TEXT')};
}}
QLineEdit {{
    background: {theme.get('BG_INPUT')};
    color: {theme.get('FG_TEXT')};
    border: 1px solid {theme.get('BORDER')};
    border-radius: 3px;
    padding: 3px 6px;
}}
QLineEdit:focus {{ border-color: {theme.get('ACCENT_LIGHT')}; }}
QPushButton {{
    background: {theme.get('BG_INPUT')};
    color: {theme.get('FG_TEXT')};
    border: 1px solid {theme.get('BORDER')};
    border-radius: 4px;
    padding: 4px 12px;
}}
QPushButton:hover  {{ background: {theme.get('BORDER')}; }}
QPushButton:pressed {{ background: {theme.get('BG_PANEL')}; }}
QDialogButtonBox QPushButton {{ min-width: 70px; }}
"""


# ── Unsaved changes: summary + Save / Discard / Cancel gate ───────────────────

def _summary_text(diff: dict, detail: bool) -> str:
    if not diff:
        return "No database changes."
    lines = []
    for tbl, d in sorted(diff.items()):
        lines.append(f"{tbl}: {len(d['added'])} added, "
                     f"{len(d['removed'])} removed, "
                     f"{len(d['edited'])} edited")
        if not detail:
            continue
        for r in d['added'][:50]:
            lines.append(f"   + {_row_label(tbl, r)}")
        for r in d['removed'][:50]:
            lines.append(f"   − {_row_label(tbl, r)}")
        for key, ch in d['edited'][:50]:
            _c = ", ".join(f"{c}: {o!r} → {n!r}" for c, (o, n) in ch.items())
            lines.append(f"   ~ {key}  {_c}")
        _n = len(d['added']) + len(d['removed']) + len(d['edited'])
        if _n > 150:
            lines.append("   … (showing first 50 of each)")
    return "\n".join(lines)


def _row_label(tbl, r):
    for k in ('arid', 'orid', 'wfid', 'evid', 'magid', 'ampid', 'inid'):
        if k in r:
            break
    else:
        k = None
    bits = [f"{k}={r[k]}"] if k else []
    for c in ('sta', 'chan', 'iphase', 'phase'):
        if r.get(c) not in (None, '', '-'):
            bits.append(str(r[c]))
    return " ".join(bits) or str(r)


def show_save_summary(parent=None, proj=None) -> None:
    """Read-only summary of what Save Project would write."""
    from PySide6.QtWidgets import QPlainTextEdit
    proj = proj or _st._project[0]
    if proj is None:
        return
    diff = {}
    if proj.uses_workcopy:
        try:
            from ..analysis.workcopy import diff_working_copy
            diff = diff_working_copy(proj.path)
        except Exception as e:
            print(f"  save summary failed: {e}")
    dlg = QDialog(parent or _st.main_window[0])
    dlg.setWindowTitle(f"Unsaved changes — {proj.name}")
    dlg.setStyleSheet(_qss())
    dlg.resize(640, 420)
    lay = QVBoxLayout(dlg)
    txt = QPlainTextEdit()
    txt.setReadOnly(True)
    txt.setPlainText(_summary_text(diff, False))
    lay.addWidget(txt)
    row = QHBoxLayout()
    det = QPushButton("Show details")
    ok = QPushButton("Close")
    row.addWidget(det)
    row.addStretch()
    row.addWidget(ok)
    lay.addLayout(row)
    _st_det = [False]
    def _toggle():
        _st_det[0] = not _st_det[0]
        txt.setPlainText(_summary_text(diff, _st_det[0]))
        det.setText("Hide details" if _st_det[0] else "Show details")
    det.clicked.connect(_toggle)
    ok.clicked.connect(dlg.accept)
    dlg.exec()


def confirm_unsaved(action: str = "closing") -> bool:
    """If the open project has unsaved changes, ask Save / Discard / Cancel.
    Returns True when the caller may proceed (saved or discarded),
    False on Cancel.  Discard leaves the working copy for close_project
    to delete; project.db is untouched."""
    proj = _st._project[0]
    if proj is None or not getattr(proj, 'dirty', False):
        return True
    while True:
        box = QMessageBox(_st.main_window[0])
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved changes")
        box.setText(f"Save changes to '{proj.name}' before {action}?")
        b_save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
        b_disc = box.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
        b_show = box.addButton("Show changes", QMessageBox.ButtonRole.HelpRole)
        b_canc = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(b_canc)
        box.exec()
        c = box.clickedButton()
        if c is b_show:
            show_save_summary(proj=proj)
            continue
        if c is b_save:
            return save_project_action(confirm=False)
        if c is b_disc:
            proj.dirty = False
            return True
        return False


def new_project_dialog():
    """Show the New Project dialog; create project on OK."""
    if not confirm_unsaved("creating a new project"):
        return
    dlg = QDialog(_st.main_window[0])
    dlg.setWindowTitle("New Project")
    dlg.setStyleSheet(_qss())
    dlg.setMinimumWidth(420)

    form = QFormLayout()
    form.setSpacing(8)
    form.setContentsMargins(12, 12, 12, 4)

    name_edit   = QLineEdit()
    author_edit = QLineEdit()
    dir_edit    = QLineEdit()
    dir_edit.setPlaceholderText("Select a directory…")

    browse_btn = QPushButton("Browse…")
    dir_row = QHBoxLayout()
    dir_row.setSpacing(6)
    dir_row.addWidget(dir_edit)
    dir_row.addWidget(browse_btn)

    form.addRow("Project name:", name_edit)
    form.addRow("Author (opt.):", author_edit)
    form.addRow("Directory:", dir_row)

    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color: {theme.get('BORDER')};")

    btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    btns.setStyleSheet(_qss())

    layout = QVBoxLayout(dlg)
    layout.addLayout(form)
    layout.addWidget(sep)
    layout.addWidget(btns)

    def _browse():
        d = QFileDialog.getExistingDirectory(dlg, "Choose project directory",
                                             os.path.expanduser("~"))
        if d:
            dir_edit.setText(d)
            if not name_edit.text().strip():
                name_edit.setText(os.path.basename(d))

    browse_btn.clicked.connect(_browse)
    btns.accepted.connect(dlg.accept)
    btns.rejected.connect(dlg.reject)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return

    name      = name_edit.text().strip()
    author    = author_edit.text().strip()
    directory = dir_edit.text().strip()

    if not name:
        QMessageBox.warning(_st.main_window[0], "Missing name",
                            "Please enter a project name.")
        return
    if not directory or not os.path.isdir(directory):
        QMessageBox.warning(_st.main_window[0], "Bad directory",
                            "Please choose a valid directory.")
        return

    try:
        from ..analysis.project import (
            new_project, sync_session_from_state, save_project,
        )
        # Copy the in-memory temp DB contents into the new project's file DB
        old_db = _st._db[0]
        old_proj = _st._project[0]
        proj = new_project(directory, name, author)
        if old_db is not None:
            try:
                old_db.copy_contents_to(proj.db)
            except Exception as _e:
                print(f"  Temp DB copy warning: {_e}")
            old_db.close()
        if old_proj is not None:
            from ..analysis.project import close_project as _cp
            _cp(old_proj)   # drop the old project's working copy
        _st._project[0] = proj
        _st._db[0]      = proj.db
        # Capture current runtime state (event coords, filter settings, loaded
        # files) INTO the new project before persisting — this prevents a fresh
        # default SessionState from overwriting SAC header data already in state.
        sync_session_from_state(proj)

        save_project(proj)

        win = _st.main_window[0]
        if win:
            win.setWindowTitle(f"Geophysical Waveform Viewer — {name}")
        set_status(f"Project '{name}' created")
    except Exception as exc:
        QMessageBox.critical(_st.main_window[0], "Error",
                             f"Could not create project:\n{exc}")


def open_project_dialog():
    """Show the Open Project file picker; load project on select."""
    parent = _st.main_window[0]
    if not confirm_unsaved("opening another project"):
        return
    path, _ = QFileDialog.getOpenFileName(
        parent,
        "Open Project",
        os.path.expanduser("~"),
        "GWV project (project.json);;All files (*.*)"
    )
    if not path:
        return

    directory = os.path.dirname(os.path.abspath(path))
    try:
        from ..analysis.project import open_project
        from ..picks import load_db_picks
        from ..plot.canvas import redraw

        # Clear existing data before loading new project
        from ..trace_io import clear_data
        clear_data()

        # Crash recovery: a leftover working copy newer than project.db
        # holds unsaved edits from a session that never saved or discarded.
        _recover = False
        from ..analysis.workcopy import stale_work_copy, discard_working_copy
        _stale = stale_work_copy(directory)
        if _stale:
            import datetime as _dtm
            _ts = _dtm.datetime.fromtimestamp(
                os.path.getmtime(_stale)).strftime("%Y-%m-%d %H:%M")
            _r = QMessageBox.question(
                parent, "Recover unsaved changes?",
                f"Unsaved changes from {_ts} were found (GWV did not "
                f"close normally).\n\nRecover them?  'No' discards them "
                f"and opens the last saved project.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            _recover = _r == QMessageBox.StandardButton.Yes
            if not _recover:
                discard_working_copy(directory)

        proj = open_project(directory, recover_work=_recover)
        _st._project[0] = proj
        _st._db[0]      = proj.db
        if not proj.uses_workcopy:
            QMessageBox.information(
                parent, "Live database",
                "This project uses a remote database — changes are "
                "written immediately and cannot be discarded.")
        # Stash for _finish_load (restore mode) — do NOT call restore_session_to_state
        # here; _finish_load will call it after traces are loaded so filter/scroll
        # settings are applied on top of the freshly-loaded stream, not before.
        _st.state['_pending_project_restore'] = proj

        win = _st.main_window[0]
        if win:
            win.setWindowTitle(f"Geophysical Waveform Viewer — {proj.name}")
        set_status(f"Project '{proj.name}' opened")

        # Reload waveform files recorded in the session.
        # _finish_load (connected to sigs.loaded) handles redraw + picks.
        loaded_files = proj.session.loaded_files or []
        existing = [f for f in loaded_files if os.path.exists(f)]
        missing  = [f for f in loaded_files if not os.path.exists(f)]

        if missing:
            print(f"  Open project: {len(missing)} file(s) not found: "
                  f"{missing[:3]}{'...' if len(missing) > 3 else ''}")

        if existing:
            from ..trace_io import load_files_list
            load_files_list(existing, catalog_wfdisc=False, load_mode='restore')
            # _finish_load takes over: redraw() + load_db_picks() run there
        else:
            # No files to reload — pop the pending stash, restore manually, redraw
            _st.state.pop('_pending_project_restore', None)
            from ..analysis.project import restore_session_to_state
            restore_session_to_state(proj)
            load_db_picks()
            redraw()

    except Exception as exc:
        QMessageBox.critical(parent, "Error",
                             f"Could not open project:\n{exc}")


def save_project_action(confirm: bool = True) -> bool:
    """Write the session to disk.  If no project is open, behaves like New
    Project.  confirm=True shows the change summary first.  Returns True
    on a successful save."""
    proj = _st._project[0]
    if proj is None:
        new_project_dialog()
        return _st._project[0] is not None
    if confirm and proj.dirty and proj.uses_workcopy:
        box = QMessageBox(_st.main_window[0])
        box.setWindowTitle("Save Project")
        box.setText(f"Save changes to '{proj.name}'?")
        b_save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
        b_show = box.addButton("Show changes", QMessageBox.ButtonRole.HelpRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        while True:
            box.exec()
            if box.clickedButton() is b_show:
                show_save_summary(proj=proj)
                continue
            break
        if box.clickedButton() is not b_save:
            return False
    try:
        from ..analysis.project import save_project, sync_session_from_state
        sync_session_from_state(proj)
        save_project(proj)
        set_status(f"Project '{proj.name}' saved")
        from ..plot.canvas import _update_title
        _update_title()
        return True
    except Exception as exc:
        QMessageBox.critical(_st.main_window[0], "Save error", str(exc))
        return False


def close_project_action():
    """Close the active project (picks remain on canvas but lose DB backing)."""
    proj = _st._project[0]
    if proj is None:
        return

    if not confirm_unsaved("closing"):
        return

    try:
        from ..analysis.project import close_project
        close_project(proj)
    except Exception as e:
        _dbg(2, f"dialogs.project_dialog.close_project_action swallowed: {e}")

    _st._project[0] = None
    _st._db[0]      = None

    win = _st.main_window[0]
    if win:
        win.setWindowTitle("Geophysical Waveform Viewer")
    set_status("Project closed")
