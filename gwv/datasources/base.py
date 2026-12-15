# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
datasources/base.py — DataSource abstract base class.

All data sources subclass this and implement can_read() and read().
The rest of the application only ever sees ObsPy Stream objects.
"""

from abc import ABC, abstractmethod
from obspy import Stream


class DataSource(ABC):
    """Abstract base class for all GWV data sources."""

    name:        str  = ""    # display name shown in file picker
    extensions:  list = []    # file extensions handled, e.g. ['.sac', '.SAC']
    description: str  = ""    # shown in QFileDialog filter string

    @abstractmethod
    def can_read(self, path: str) -> bool:
        """Return True if this source can handle the file/path at *path*."""
        ...

    @abstractmethod
    def read(self, path: str, **kwargs) -> Stream:
        """
        Read waveform data from *path* and return an ObsPy Stream.
        Raises on failure.
        """
        ...

    def get_time_range(self, path: str) -> tuple:
        """
        Return (UTCDateTime start, UTCDateTime end) for the data at *path*.
        Default implementation does a full read; sources may override for
        efficiency (e.g. headonly SAC read).
        """
        st = self.read(path, headonly=True)
        if not st:
            raise ValueError(f"No traces in {path}")
        return (
            min(tr.stats.starttime for tr in st),
            max(tr.stats.endtime   for tr in st),
        )

    def get_stations(self, path: str) -> list:
        """
        Return list of (network, station, channel) tuples for data at *path*.
        """
        st = self.read(path, headonly=True)
        return [(tr.stats.network, tr.stats.station, tr.stats.channel)
                for tr in st]

    def file_filter(self) -> str:
        """QFileDialog filter string, e.g. 'SAC files (*.sac *.SAC)'"""
        if self.extensions:
            exts = " ".join(f"*{e}" for e in self.extensions)
            return f"{self.description} ({exts})"
        return f"{self.description} (*.*)"
