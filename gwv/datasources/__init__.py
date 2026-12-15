# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
datasources/ — DataSource registry.

Usage:
  from gwv.datasources import get_source_for, all_sources, file_filter

  source = get_source_for("/path/to/file.sac")
  stream = source.read("/path/to/file.sac")
"""

from .base       import DataSource
from .sac        import SACDataSource
from .mseed      import MiniSEEDDataSource
from .wfdisc_source import WfDiscDataSource
from .geocsv     import GeoCSVDataSource
from .asdf_source import ASDFDataSource
from .wav        import WAVDataSource

# Registry — ordered by priority (first match wins)
_registry: list[DataSource] = [
    SACDataSource(),
    MiniSEEDDataSource(),
    WfDiscDataSource(),
    GeoCSVDataSource(),
    ASDFDataSource(),
    WAVDataSource(),
]


def register(source: DataSource):
    """Register a custom DataSource plugin at highest priority."""
    _registry.insert(0, source)


def all_sources() -> list[DataSource]:
    return list(_registry)


def get_source_for(path: str) -> DataSource | None:
    """Return the first registered source that can_read *path*, or None."""
    for src in _registry:
        try:
            if src.can_read(path):
                return src
        except Exception:
            continue
    return None


def file_filter() -> str:
    """
    Build a combined QFileDialog filter string from all registered sources.
    e.g. "All supported (*.sac *.mseed *.wfdisc *.csv);;SAC files (*.sac);;..."
    """
    all_exts = []
    parts    = []
    for src in _registry:
        if src.extensions:
            exts = " ".join(f"*{e}" for e in src.extensions)
            parts.append(f"{src.description} ({exts})")
            all_exts.extend(f"*{e}" for e in src.extensions)
    combined = "All supported (" + " ".join(all_exts) + ")"
    parts.insert(0, combined)
    parts.append("All files (*.*)")
    return ";;".join(parts)
