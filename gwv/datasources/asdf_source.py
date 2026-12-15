# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""datasources/asdf_source.py — ASDF (HDF5) data source."""

import os
from obspy import Stream
from .base import DataSource


class ASDFDataSource(DataSource):
    name        = "ASDF"
    extensions  = [".h5", ".asdf"]
    description = "ASDF files"

    def can_read(self, path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".h5", ".asdf"):
            return True
        return False

    def read(self, path: str, **kwargs) -> Stream:
        import pyasdf

        st = Stream()
        ds = pyasdf.ASDFDataSet(path, mode='r')
        try:
            for sta_name in ds.waveforms.list():
                waveform_accessor = getattr(ds.waveforms, sta_name)
                tags = waveform_accessor.get_waveform_tags()
                for tag in tags:
                    tag_st = getattr(waveform_accessor, tag)
                    st += tag_st

                # Extract station coordinates from embedded StationXML
                try:
                    inv = waveform_accessor.StationXML
                    if inv is not None:
                        for net in inv:
                            for station in net:
                                lat = station.latitude
                                lon = station.longitude
                                elev = station.elevation  # meters
                                # Stamp coordinates onto matching traces
                                for tr in st:
                                    if tr.stats.station == station.code:
                                        if not hasattr(tr.stats, 'sac') or tr.stats.sac is None:
                                            tr.stats.sac = {}
                                        tr.stats.sac['stla'] = float(lat)
                                        tr.stats.sac['stlo'] = float(lon)
                                        tr.stats.sac['stel'] = float(elev)
                except Exception as e:
                    print(f"  ASDF StationXML extract: {e}")
        finally:
            del ds

        print(f"  ASDFDataSource.read: {len(st)} trace(s) from {path}")
        return st

    def get_time_range(self, path: str) -> tuple:
        st = self.read(path)
        if not st:
            raise ValueError(f"No traces in {path}")
        return (
            min(tr.stats.starttime for tr in st),
            max(tr.stats.endtime   for tr in st),
        )
