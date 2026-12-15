# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
datasources/geocsv.py — Simple XY CSV data source.

Expected format:
  • First column: time (Unix epoch float, or ISO8601 string)
  • Remaining columns: data channels
  • Optional header row starting with '#' or with column names

Metadata (network, station, channel) is read from:
  1. A header comment like:  # NETWORK=IM  STATION=I53H1  CHANNEL=BDF
  2. The filename: NET.STA.LOC.CHAN__{starttime}.csv
  3. Defaults: network='', station=filename stem, channel='CSV'
"""

import os
import re
import numpy as np
from obspy import Stream, Trace, UTCDateTime
from .base import DataSource


class GeoCSVDataSource(DataSource):
    name        = "GeoCSV"
    extensions  = [".csv", ".txt", ".dat"]
    description = "XY CSV / text files"

    def can_read(self, path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        return ext in (".csv", ".txt", ".dat")

    def read(self, path: str, **kwargs) -> Stream:
        net, sta, loc, chans = _parse_header_meta(path)
        data_cols, times     = _read_columns(path)
        if times is None or len(times) == 0:
            raise ValueError(f"Could not parse time column from {path}")

        st = Stream()
        for col_idx, col_data in enumerate(data_cols):
            chan = chans[col_idx] if col_idx < len(chans) else f"CH{col_idx}"
            tr   = Trace(data=col_data.astype(np.float64))
            tr.stats.network   = net
            tr.stats.station   = sta
            tr.stats.location  = loc
            tr.stats.channel   = chan
            tr.stats.starttime = UTCDateTime(times[0])
            if len(times) > 1:
                dt = float(np.median(np.diff(times)))
                if dt > 0:
                    tr.stats.sampling_rate = 1.0 / dt
            st.append(tr)
        return st


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_header_meta(path: str) -> tuple:
    """Return (network, station, location, [channel, ...]) from file header or name."""
    net, sta, loc, chans = '', '', '', []

    # Try filename pattern: NET.STA.LOC.CHAN__*.csv
    stem = os.path.splitext(os.path.basename(path))[0]
    m    = re.match(r'^([^.]+)\.([^.]+)\.([^_]*)\.([^_]+)', stem)
    if m:
        net, sta, loc = m.group(1), m.group(2), m.group(3)
        chans = [m.group(4)]

    # Scan header comments for explicit metadata
    with open(path, 'r', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line or not line.startswith('#'):
                break
            for key, attr in [('NETWORK', 'net'), ('STATION', 'sta'),
                               ('LOCATION', 'loc'), ('CHANNEL', 'chan')]:
                km = re.search(rf'{key}\s*[=:]\s*(\S+)', line, re.IGNORECASE)
                if km:
                    val = km.group(1)
                    if attr == 'net':   net   = val
                    elif attr == 'sta': sta   = val
                    elif attr == 'loc': loc   = val
                    elif attr == 'chan':chans = [val]

    if not sta:
        sta = os.path.splitext(os.path.basename(path))[0][:6]
    if not chans:
        chans = ['CSV']
    return net, sta, loc, chans


def _read_columns(path: str) -> tuple:
    """Return (list_of_data_arrays, time_array) from a CSV file."""
    times    = []
    data_buf = []

    with open(path, 'r', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            # Skip column-name header row if it contains non-numeric text
            parts = line.replace(',', ' ').split()
            if not parts:
                continue
            try:
                # Try epoch float first
                t = float(parts[0])
            except ValueError:
                # Try ISO8601
                try:
                    t = UTCDateTime(parts[0]).timestamp
                except Exception:
                    continue   # skip header row

            try:
                vals = [float(p) for p in parts[1:]]
            except ValueError:
                continue

            times.append(t)
            data_buf.append(vals)

    if not times:
        return [], None

    times    = np.array(times)
    data_mat = np.array(data_buf)   # shape (n_samples, n_channels)
    cols     = [data_mat[:, i] for i in range(data_mat.shape[1])] \
               if data_mat.ndim == 2 and data_mat.shape[1] > 0 else []
    return cols, times
