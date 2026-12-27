# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""datasources/fdsn_client.py — the ONE way GWV makes an ObsPy FDSN client.

ObsPy's default start-up "service discovery" fetches each service's
application.wadl.  If any one of those fetches fails once (a momentary
5xx / timeout — EarthScope, Raspberry Shake), ObsPy keeps the PARTIAL
result (e.g. station but no dataselect) and caches it in a class-level dict
for the life of the process.  GWV is long-running, so a single hiccup left
every later client for that data center without dataselect ("The current
client does not have a dataselect service") until GWV was restarted.

GWV therefore never uses discovery: ObsPy then assumes the standard fdsnws
services, nothing is cached, and a real outage surfaces as a real HTTP error
on the request that hit it.  No extra network check is made.
"""

from obspy.clients.fdsn import Client

# Slow servers get more time per request (RASPISHAKE: 5–60 s per request)
_MIN_TIMEOUT = {"RASPISHAKE": 120}


def make_fdsn_client(datacenter: str, timeout: float = 30):
    """ObsPy FDSN Client for *datacenter* (short name or base URL) with
    service discovery off — see module docstring."""
    timeout = max(timeout, _MIN_TIMEOUT.get(datacenter, 0))
    return Client(datacenter, timeout=timeout, _discover_services=False)


# EarthScope download limits (data-announcements, Oct–Dec 2026): over the
# hourly or daily volume limit the dataselect service answers HTTP 429 and
# blocks the address until the top of the next hour (hourly limit) or
# midnight UTC (daily limit).  Without an account the limit is 1 GB/day
# per IP address; signed-in users get 1 TB/day.  GWV cannot sign in yet
# (ObsPy 1.5 has no EarthScope token support).  Retrying does not help.
DOWNLOAD_LIMIT_MSG = (
    "The data center's download limit has been reached (HTTP 429 — too "
    "much data downloaded from this network address in the last hour or "
    "today).  Downloads are blocked until the top of the next hour "
    "(hourly limit) or until midnight UTC (daily limit).\n\n"
    "EarthScope allows 1 GB per day per IP address without an account — "
    "shared with everyone on the same network (campus, lab, VPN).  "
    "Request less data (fewer channels or a shorter window), or try "
    "again after the reset.")


# One line for the status bar
DOWNLOAD_LIMIT_SHORT = (
    "Download limit reached (HTTP 429): blocked until the top of the hour "
    "or midnight UTC — EarthScope allows 1 GB/day per IP without an account.")


def is_download_limit(exc) -> bool:
    """True if *exc* is a data center's rate / download-limit refusal
    (HTTP 429) — retrying will not help until the limit resets."""
    try:
        from obspy.clients.fdsn.header import FDSNTooManyRequestsException
        if isinstance(exc, FDSNTooManyRequestsException):
            return True
    except ImportError:
        pass
    m = str(exc)
    # the status-code line only — EarthScope error pages carry timestamps
    # (e.g. 11:50:04.635429) that a bare "429" would match by accident
    return ("HTTP Status code: 429" in m or "HTTP code: 429" in m
            or "too many requests in a given amount of time" in m.lower())
