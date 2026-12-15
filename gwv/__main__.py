# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

import os
import sys

os.environ["PYQTGRAPH_QT_LIB"] = "PySide6"

# ── Linux / Wayland workarounds ───────────────────────────────────────────────
if sys.platform == "linux":
    # Force XWayland (xcb) on Wayland sessions to avoid orphaned windows,
    # invisible cursors, and broken resize handles.
    if (os.environ.get("XDG_SESSION_TYPE") == "wayland"
            and "QT_QPA_PLATFORM" not in os.environ):
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    # Check for libxcb-cursor0 — required on Ubuntu for mouse cursor visibility.
    try:
        import ctypes
        ctypes.cdll.LoadLibrary("libxcb-cursor.so.0")
    except OSError:
        print("\n  WARNING: libxcb-cursor0 is not installed.")
        print("  The mouse cursor may be invisible over GWV windows.")
        print("  Fix:  sudo apt install libxcb-cursor0\n")

from .app import main
main()
