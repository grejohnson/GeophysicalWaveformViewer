# Licensing

GWV is released under the **BSD 3-Clause License** — see [LICENSE](LICENSE).
Copyright (c) 2026, Gregory A. Johnson.

## Third-party dependencies

GWV depends on the following libraries, which are distributed under their own licenses.
Nothing in GWV's license alters or restricts the terms under which they are provided.

| Library | License |
|---|---|
| PySide6 (Qt for Python) | LGPL-3.0 |
| ObsPy | LGPL-3.0 |
| NumPy | BSD-3-Clause |
| SciPy | BSD-3-Clause |
| Matplotlib | Matplotlib License (BSD-compatible) |
| PyQtGraph | MIT |
| Pillow | MIT-CMU (HPND) |
| SQLAlchemy | MIT |
| pyasdf | BSD-3-Clause |
| h5py | BSD-3-Clause (via pyasdf) |

GWV uses only the LGPL modules of Qt (QtCore, QtGui, QtWidgets, QtOpenGLWidgets) through
PySide6, and imports ObsPy rather than copying its code. Users retain all rights granted
to them under the LGPL with respect to PySide6 and ObsPy, including the right to modify
those libraries and to relink GWV against modified versions.

## Data

Map data from Natural Earth (public domain). Bulletins, waveforms and station metadata
are fetched from their providers at run time and remain under the providers' terms;
sources and scientific references are listed in [CREDITS.md](CREDITS.md).
