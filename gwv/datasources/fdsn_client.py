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
