# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/workcopy.py — SQLite working-copy lifecycle for project.db.

Nothing done in a session may change the saved project until the analyst
clicks Save Project:

  open   → project.db is backed up (sqlite3 backup API) to
           <project>/.project.db.work and the session connects to the
           working copy only; the saved project.db is never opened for
           writing during the session.
  save   → the working copy is backed up to a temp file next to
           project.db, then os.replace()d onto it (atomic — a crash
           mid-save leaves the old project.db intact).
  close  → Discard deletes the working copy; the saved file is untouched.
  crash  → a leftover .project.db.work newer than project.db offers
           recovery on the next open.
"""

from gwv.constants import dbg as _dbg
import os
import sqlite3

WORK_NAME = ".project.db.work"


def work_path(directory: str) -> str:
    return os.path.join(directory, WORK_NAME)


def _sqlite_backup(src_path: str, dst_path: str):
    """Copy an SQLite DB with the backup API (consistent even mid-write)."""
    src = sqlite3.connect(src_path)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def make_working_copy(directory: str) -> str:
    """Back project.db up to the working copy; returns the work path."""
    db_path = os.path.join(directory, "project.db")
    wpath = work_path(directory)
    if os.path.exists(wpath):
        os.remove(wpath)
    if os.path.exists(db_path):
        _sqlite_backup(db_path, wpath)
    return wpath


def stale_work_copy(directory: str) -> str | None:
    """Path of a leftover working copy newer than project.db, else None.
    (A session that saved or discarded cleanly deletes its working copy,
    so a leftover one means a crash with unsaved changes.)"""
    wpath = work_path(directory)
    if not os.path.exists(wpath):
        return None
    db_path = os.path.join(directory, "project.db")
    try:
        if (not os.path.exists(db_path)
                or os.path.getmtime(wpath) >= os.path.getmtime(db_path)):
            return wpath
    except OSError:
        pass
    return None


def commit_working_copy(directory: str):
    """Atomically replace project.db with the working copy."""
    wpath = work_path(directory)
    if not os.path.exists(wpath):
        return
    db_path = os.path.join(directory, "project.db")
    tmp = db_path + ".saving"
    _sqlite_backup(wpath, tmp)
    os.replace(tmp, db_path)


def discard_working_copy(directory: str):
    """Delete the working copy (changes are gone; project.db untouched)."""
    wpath = work_path(directory)
    try:
        if os.path.exists(wpath):
            os.remove(wpath)
    except OSError as e:
        _dbg(1, f"workcopy.discard swallowed: {e}")


# ── Save summary: diff working copy vs saved project.db ───────────────────────

def diff_working_copy(directory: str) -> dict:
    """
    Compare the working copy against the saved project.db.

    Returns {table: {'added': [row dicts], 'removed': [row dicts],
                     'edited': [(key tuple, {col: (old, new)})]}}
    for tables with changes only.  lddate is ignored.  Net differences
    only: a row added then deleted in the session shows nothing.
    """
    wpath = work_path(directory)
    db_path = os.path.join(directory, "project.db")
    out = {}
    if not os.path.exists(wpath):
        return out

    # All table reads go through GWVDatabase, opened read-only (init=False:
    # no schema creation or purge — the SAVED project.db must not change)
    from .db import GWVDatabase
    work = GWVDatabase(f"sqlite:///{wpath}", init=False)
    saved_db = (GWVDatabase(f"sqlite:///{db_path}", init=False)
                if os.path.exists(db_path) else None)
    try:
        w_snap = work.table_snapshot()
        s_snap = saved_db.table_snapshot() if saved_db is not None else {}
    finally:
        work.close()
        if saved_db is not None:
            saved_db.close()
    for tname, (pks, work_rows) in w_snap.items():
        saved_rows = s_snap.get(tname, (pks, {}))[1]
        added   = [work_rows[k] for k in work_rows if k not in saved_rows]
        removed = [saved_rows[k] for k in saved_rows if k not in work_rows]
        edited  = []
        for k in work_rows:
            if k not in saved_rows:
                continue
            w, sv = work_rows[k], saved_rows[k]
            ch = {c: (sv.get(c), w.get(c)) for c in w
                  if c != 'lddate' and sv.get(c) != w.get(c)}
            if ch:
                edited.append((k, ch))
        if added or removed or edited:
            out[tname] = {'added': added, 'removed': removed,
                          'edited': edited}
    return out
