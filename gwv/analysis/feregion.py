# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/feregion.py — Flinn-Engdahl geographic regions (Qt-free).

The 1995 revision of the Flinn-Engdahl regionalization (757 geographic
regions), as used by the ISC and USGS ("southern Ontario, Canada (470)"),
via ObsPy's built-in tables.  Fills CSS origin.grn and the gregion table.
The 50-region seismic grouping (origin.srn) is not in ObsPy's tables and is
left at -1.
"""

from functools import lru_cache

_SMALL = {'of', 'and', 'the', 'de', 'del', 'la', 'el', 'des', 'du'}


@lru_cache(maxsize=1)
def _fe():
    from obspy.geodetics import FlinnEngdahl
    return FlinnEngdahl()


@lru_cache(maxsize=8192)
def _lookup(lat3, lon3):
    try:
        fe = _fe()
        return int(fe.get_number(lon3, lat3)), fe.get_region(lon3, lat3)
    except Exception:
        return -1, ""


def fe_region(lat, lon):
    """(grn, NAME) for a location — grn -1 / "" when unknown or invalid."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return -1, ""
    if not (-90.0 <= lat <= 90.0) or not (-360.0 <= lon <= 360.0):
        return -1, ""
    lon = (lon + 180.0) % 360.0 - 180.0
    return _lookup(round(lat, 3), round(lon, 3))


def pretty(name):
    """'SOUTHERN ONTARIO, CANADA' → 'Southern Ontario, Canada'."""
    words = (name or "").lower().split(' ')
    out = [w if (i and w in _SMALL) else w[:1].upper() + w[1:] for i, w in enumerate(words)]
    return ' '.join(out).replace('U.s.', 'U.S.')


def region_label(lat, lon, number=True):
    """'Southern Ontario, Canada (470)' — '' when the location is unknown."""
    grn, name = fe_region(lat, lon)
    if grn < 0:
        return ""
    return f"{pretty(name)} ({grn})" if number else pretty(name)
