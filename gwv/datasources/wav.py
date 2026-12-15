# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
datasources/wav.py — audio WAV file data source.

WAV carries no timing or station metadata, so both are recovered from
the filename convention

    YYYYMMDD_HHMMSS_<station>[_<anything>].wav
    e.g.  20260816_010600_iphone_8kHz.wav
          → start 2026-08-16T01:06:00, sta IPHONE, chan MIC

The sample rate always comes from the WAV header (trailing tokens like
"8kHz" are informational only).  If the filename does not match the
convention the trace keeps ObsPy's epoch-zero start time (1970-01-01) —
deliberately, so a missing timestamp is obvious rather than silently
guessed — and the station falls back to the filename stem.

Amplitudes are raw audio counts: no instrument response exists, so
response removal / physical amplitudes do not apply.  Display,
filtering, PSD shape, and spectrograms all work.
"""

import os
import re

from obspy import read, Stream, UTCDateTime

from .base import DataSource

# YYYYMMDD_HHMMSS at the start of the filename, then an optional
# station token after the next underscore.
_NAME_RE = re.compile(
    r"^(?P<date>\d{8})_(?P<time>\d{6})(?:_(?P<sta>[A-Za-z0-9\-]+))?")


class WAVDataSource(DataSource):
    name        = "WAV"
    extensions  = [".wav", ".WAV"]
    description = "WAV audio files"

    def can_read(self, path: str) -> bool:
        return os.path.splitext(path)[1].lower() == ".wav"

    def read(self, path: str, **kwargs) -> Stream:
        st = read(path, format="WAV", **kwargs)

        stem = os.path.splitext(os.path.basename(path))[0]
        m = _NAME_RE.match(stem)
        t0 = None
        sta = stem
        if m:
            try:
                t0 = UTCDateTime.strptime(
                    m.group("date") + m.group("time"), "%Y%m%d%H%M%S")
            except ValueError:
                t0 = None      # e.g. 99999999_999999 — keep epoch zero
            if m.group("sta"):
                sta = m.group("sta")
        # CSS sta field is 6 chars
        sta = re.sub(r"[^A-Za-z0-9]", "", sta).upper()[:6] or "WAV"

        multi = len(st) > 1
        for i, tr in enumerate(st):
            if t0 is not None:
                tr.stats.starttime = t0
            tr.stats.network = ""
            tr.stats.station = sta
            tr.stats.location = ""
            # Stereo/multichannel files become one trace per channel.
            tr.stats.channel = f"MIC{i + 1}" if multi else "MIC"
        return st
