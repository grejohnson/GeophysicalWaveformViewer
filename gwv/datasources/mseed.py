# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""datasources/mseed.py — MiniSEED data source."""

import os
from obspy import read, Stream
from .base import DataSource


class MiniSEEDDataSource(DataSource):
    name        = "MiniSEED"
    extensions  = [".mseed", ".miniseed", ".ms", ".msd"]
    description = "MiniSEED files"

    def can_read(self, path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".mseed", ".miniseed", ".ms", ".msd"):
            return True
        # Check record header magic: bytes 6-7 = 'D', 'R', 'Q', or 'M'
        try:
            with open(path, "rb") as f:
                f.seek(6)
                marker = f.read(1)
            return marker in (b'D', b'R', b'Q', b'M')
        except Exception:
            return False

    def read(self, path: str, **kwargs) -> Stream:
        return read(path, format="MSEED", **kwargs)

    def get_time_range(self, path: str) -> tuple:
        st = read(path, format="MSEED", headonly=True)
        return (
            min(tr.stats.starttime for tr in st),
            max(tr.stats.endtime   for tr in st),
        )
