# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""datasources/sac.py — SAC file data source."""

import os
from obspy import read, Stream
from .base import DataSource


def sac_reftime(tr):
    """The SAC reference time of *tr* — what header times (o, a, t0…) are
    relative to.  ObsPy keeps a copied/read header's nz* reference time on
    write (b then absorbs the offset), so this is NOT always starttime.
    Falls back to starttime when the header has no valid reference."""
    try:
        from obspy.io.sac.util import get_sac_reftime
        return get_sac_reftime(getattr(tr.stats, 'sac', None) or {})
    except Exception:
        return tr.stats.starttime


def sac_origin_offset(tr, ev_time) -> float:
    """SAC 'o' header for an absolute origin epoch *ev_time*."""
    return float(ev_time) - float(sac_reftime(tr))


class SACDataSource(DataSource):
    name        = "SAC"
    extensions  = [".sac", ".SAC", ".s"]
    description = "SAC files"

    def can_read(self, path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".sac", ".s"):
            return True
        return False

    def read(self, path: str, **kwargs) -> Stream:
        return read(path, format="SAC", **kwargs)

    def get_time_range(self, path: str) -> tuple:
        st = read(path, format="SAC", headonly=True)
        return (
            min(tr.stats.starttime for tr in st),
            max(tr.stats.endtime   for tr in st),
        )
