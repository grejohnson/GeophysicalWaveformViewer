# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
location/base.py — Base class and result dataclass for event locators.

Subclass LocatorBase and implement locate() to add a custom location method.
Register with gwv.location.register(MyLocator()) to make it available
in the Location dialog.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class LocationResult:
    """Immutable result returned by every locator."""
    lat: float
    lon: float
    depth: float              # km
    time: float               # epoch seconds
    rms: float                # RMS residual (seconds)
    nass: int                 # number of associated arrivals used
    ndef: int                 # number of defining phases
    converged: bool
    iterations: int
    residuals: dict           # {arid: timeres_seconds}
    # CSS 3.0 origerr covariance (km² / s²)
    sxx: float = -1.0
    syy: float = -1.0
    szz: float = -1.0
    stt: float = -1.0
    sxy: float = -1.0
    sxz: float = -1.0
    syz: float = -1.0
    stx: float = -1.0
    sty: float = -1.0
    stz: float = -1.0
    sdobs: float = -1.0      # std error of observation (s)
    smajax: float = -1.0     # semi-major axis of error ellipse (km)
    sminax: float = -1.0     # semi-minor axis (km)
    strike: float = -1.0     # strike of semi-major axis (deg)
    sdepth: float = -1.0     # depth uncertainty (km)
    stime: float = -1.0      # origin time uncertainty (s)
    conf: float = 0.90       # confidence level
    algorithm: str = ""       # populates origin.algorithm
    note: str = ""            # user-visible note (e.g. centroid re-seed)


class LocatorBase(ABC):
    """Abstract base for all event location methods.

    Subclass this to implement a custom locator.  The locate() method
    receives plain dicts (never DB objects) and returns a LocationResult.
    """

    name: str = ""
    description: str = ""
    supports_depth: bool = True   # False → depth fixed (e.g. infrasound)

    @abstractmethod
    def locate(self, picks, stations, initial_origin, options=None):
        """
        Run the location algorithm.

        Parameters
        ----------
        picks : list[dict]
            Each dict: {arid, sta, chan, time, phase, uncertainty,
                        azimuth, slow} plus optional
              delaz          — 1-σ back-azimuth uncertainty (deg); > 0
                               weights the azimuth row statistically;
              time_defining  — False = azimuth-only pick: its azimuth
                               may be used, its time must NOT be
                               (default True).
        stations : dict[str, dict]
            sta → {lat, lon, elev} from the site table.
        initial_origin : dict
            {lat, lon, depth, time} — starting guess.
        options : dict or None
            Method-specific options.

        Returns
        -------
        LocationResult or None on failure.
        """
        ...
