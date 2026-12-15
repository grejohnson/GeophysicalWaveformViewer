# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
constants.py — Compile-time constants and defaults.
Never mutated at runtime.  Safe to import from any module.
"""
import os

# ── Debug verbosity (set via --debug[=N] flag or GWV_DEBUG=N env var) ─────
# 0 = off.  Level guide:
#   1-2  errors/warnings that are otherwise swallowed (except: pass sites)
#   3-4  lifecycle events (load/save/project open, mode changes)
#   5-6  per-operation detail (the legacy DEBUG prints)
#   7-8  per-trace / per-row detail inside loops
#   9-10 hot-path spam (cursor/redraw events)
# GWV_DEBUG=true (or bare --debug) means level 5.
def _env_debug_level() -> int:
    v = os.environ.get("GWV_DEBUG", "").strip().lower()
    if v in ("", "0", "false", "no", "off"):
        return 0
    if v in ("true", "yes", "on"):
        return 5
    try:
        return max(0, min(10, int(v)))
    except ValueError:
        return 5

DEBUG_LEVEL = _env_debug_level()
DEBUG = DEBUG_LEVEL >= 5      # legacy bool — gates the original verbose prints


def dbg(level: int, msg: str):
    """Print *msg* when DEBUG_LEVEL >= level (1=errors … 10=hot-path spam)."""
    from . import constants as _self          # read current (possibly CLI-set) level
    if _self.DEBUG_LEVEL >= level:
        print(msg)

# ── App defaults ───────────────────────────────────────────────────────────────
DEFAULT_DIR       = ""
MAX_PTS           = 3000
TRACE_SCALE       = 0.10
VISIBLE_LANES     = 20       # NOTE: app/state.py shadows this with a mutable copy
MAX_VISIBLE_LANES = 70
_QWIDGETSIZE_MAX  = 16777215  # Qt's internal maximum widget dimension

# ── Trace colour palettes ──────────────────────────────────────────────────────
# Moved to theme.py (COLORMAPS_DARK / COLORMAPS_LIGHT); use theme.colors() /
# theme.colormaps() at runtime.

# ── PSD output modes ───────────────────────────────────────────────────────────
_PSD_OUT_KEYS   = ["VEL",            "DISP",             "ACC",              "PRESSURE",      "COUNTS"]
_PSD_OUT_LABELS = ["Velocity (m/s)", "Displacement (m)", "Acceleration (m/s²)", "Pressure (Pa)", "Counts (raw)"]

# ── PSD noise model options (channel-type-aware) ───────────────────────────────
_SEISMIC_NOISE_MODELS = ["None", "Peterson NLNM/NHNM"]
_INFRASOUND_NOISE_MODELS = [
    "None",
    "IDC (Brown et al.)",
    "Bowman 2005",
    "Marty 2019",
    "Wenz 1962 (hydroacoustic)",
    "Microbarom Band",
    "Raspet (requires G2S profile)",
]

# ── FDSN data centres ──────────────────────────────────────────────────────────
# Names are ObsPy fdsn Client short codes (obspy URL_MAPPINGS).  Note the
# centers are federated, not mirrors: each only serves the networks it hosts,
# so an empty result from e.g. GEOFON for a US query is normal.
# EARTHSCOPE = former IRIS DMC; IRISPH5 = PH5 temporary-experiment archive.
# (ObsPy named client, dropdown description) — description shown after
# the client name in the FDSN Data center combo.
_FDSN_CLIENTS = [
    ("EARTHSCOPE", "EarthScope Consortium, USA"),
    ("AUSPASS",    "AusPass Network, Australia"),
    ("BGR",        "Federal Institute for Geosciences (BGR), Germany"),
    ("BGS",        "British Geological Survey, UK"),
    ("EIDA",       "EIDA — all European nodes in one request (GFZ, INGV, ORFEUS, NOA…)"),
    ("EPOSFR",     "EPOS-France (RESIF)"),
    ("ETH",        "Swiss Seismological Service, ETH Zurich"),
    ("GEOFON",     "GEOFON, GFZ Potsdam"),
    ("GEONET",     "GeoNet, New Zealand"),
    ("ICGC",       "Cartographic and Geological Institute, Catalonia"),
    ("IESDMC",     "Institute of Earth Sciences (BATS), Taiwan"),
    ("IGN",        "National Geographic Institute, Spain"),
    ("INGV",       "National Institute of Geophysics and Volcanology, Italy"),
    ("IPGP",       "Paris Institute of Earth Physics, France"),
    ("IRISPH5",    "EarthScope PH5 temporary experiments"),
    ("KNMI",       "Royal Netherlands Meteorological Institute"),
    ("KOERI",      "Kandilli Observatory & Earthquake Research Institute, Turkey"),
    ("LMU",        "Ludwig Maximilian University of Munich, Germany"),
    ("NCEDC",      "Northern California Earthquake Data Center"),
    ("NIEP",       "National Institute for Earth Physics, Romania"),
    ("NOA",        "National Observatory of Athens, Greece"),
    ("NRCAN",      "Natural Resources Canada"),
    ("ORFEUS",     "Observatories and Research Facilities for European Seismology"),
    ("RASPISHAKE", "Raspberry Shake Citizen Network"),
    ("SCEDC",      "Southern California Earthquake Data Center"),
    ("TEXNET",     "TexNet Seismic Network, Texas"),
    ("UIB-NORSAR", "NORSAR Arrays, Norway"),
    ("USP",        "University of São Paulo, Brazil"),
]

# ── Filter presets ─────────────────────────────────────────────────────────────
_PRESET_FILE = os.path.expanduser("~/.config/gwv/presets.json")
_DEFAULT_PRESETS = [
    ("0.002-0.01Hz",  0.002, 0.01),
    ("0.005-0.05Hz",  0.005, 0.05),
    ("0.01-0.1Hz",    0.01,  0.1),
    ("0.01-1.0Hz",    0.01,  1.0),
    ("0.02-0.1Hz",    0.02,  0.1),
    ("0.02-0.2Hz",    0.02,  0.2),
    ("0.05-0.5Hz",    0.05,  0.5),
    ("0.1-0.35Hz",    0.1,   0.35),
    ("0.5-5.0Hz",     0.5,   5.0),
    ("0.5-2.0Hz",     0.5,   2.0),
    ("0.7-2.0Hz",     0.7,   2.0),
    ("0.7-2.5Hz",     0.7,   2.5),
    ("1.0-3.0Hz",     1.0,   3.0),
    ("1.2-3.2Hz",     1.2,   3.2),
    ("1.5-3.5Hz",     1.5,   3.5),
    ("1.7-3.7Hz",     1.7,   3.7),
    ("2.0-4.0Hz",     2.0,   4.0),
    ("2.5-5.0Hz",     2.5,   5.0),
    ("3.0-5.0Hz",     3.0,   5.0),
    ("3.0-6.0Hz",     3.0,   6.0),
    ("4.0-8.0Hz",     4.0,   8.0),
    ("5.0-9.0Hz",     5.0,   9.0),
    ("5.0-10.0Hz",    5.0,  10.0),
    ("1.0-10.0Hz",    1.0,  10.0),
    ("1.0-15.0Hz",    1.0,  15.0),
    ("5.0-15.0Hz",    5.0,  15.0),
    ("Custom",        None,  None),
]

# ── Pressure (infrasound) channel test — the ONE rule ─────────────────────────
def is_pressure_chan(chan) -> bool:
    """True if the SEED channel code is a pressure sensor.

    FDSN source identifiers: instrument code (2nd char) 'D' = pressure
    (barometer / microbarometer / infrasound / hydrophone).  Instrument
    code 'F' is a MAGNETOMETER — the 'F' that means infrasound is the
    subsource code (3rd char, e.g. BDF), so 'F' must NOT match here.
    Works on packed channels too (BDFH5 → 'D').
    """
    c = str(chan or '').strip()
    return len(c) >= 2 and c[1].upper() == 'D'


# ── Phase lists ───────────────────────────────────────────────────────────────
# Seismic channel codes that trigger the seismic-first phase menu.
# Codes not in this set fall through to the dsp._is_infrasound_channel
# heuristic (2nd char 'D' = pressure → infrasound-first, else seismic-first).
SEISMIC_CHANNEL_PREFIXES = ('BH', 'HH', 'EH', 'SH', 'LH', 'MH', 'SH',
                             'BL', 'HL', 'EL', 'SL',
                             'BZ', 'HZ', 'EZ', 'SZ',
                             'HN', 'BN', 'EN',
                             'HE', 'BE', 'EE')

# ── Channel name normalization ────────────────────────────────────────────────
# Canonical channel codes known to GWV. Real-world data sometimes
# arrives with the location code glued onto the channel field (BHE00, BHZ10).
# normalize_channel() strips up to 2 trailing extra characters when the
# leading part is a known code. Unknown codes are NOT rejected — they load
# as-is (field collects often use non-standard names) with an informational
# popup; channel-aware features fall back to the heuristic in
# dsp._is_infrasound_channel (2nd char 'D' = pressure, else seismic).

# SEED band codes (F G D C E S H B M L V U R P T Q A O), seismic instrument
# codes (H high-gain, L low-gain, G gravimeter, M mass position, N
# accelerometer, P geophone), and pressure (D + F infrasound, H hydrophone,
# O outside, I inside).  2-char CSS short codes keep their original bands
# only — wider sets would make 4-char packed names ambiguous.
_CHAN_BANDS        = ('F', 'G', 'D', 'C', 'E', 'S', 'H', 'B', 'M', 'L',
                      'V', 'U', 'R', 'P', 'T', 'Q', 'A', 'O')
_CHAN_INSTRUMENTS  = ('H', 'L', 'G', 'M', 'N', 'P')
_CHAN_ORIENTATIONS = ('Z', 'N', 'E', '1', '2', 'R', 'T')
_CHAN_PRESSURE     = ('F', 'H', 'O', 'I')
_CSS_SHORT_BANDS   = ('B', 'H', 'E', 'S', 'L', 'M')

ACCEPTED_CHANNELS = set()
for _b in _CHAN_BANDS:
    # 3-char SEED seismic:  band + instrument + orientation  (BHZ, HHN, VHZ…)
    for _i in _CHAN_INSTRUMENTS:
        for _o in _CHAN_ORIENTATIONS:
            ACCEPTED_CHANNELS.add(_b + _i + _o)
    # 3-char SEED pressure:  band + D + F/H/O/I  (BDF, HDH, BDO…)
    for _p in _CHAN_PRESSURE:
        ACCEPTED_CHANNELS.add(_b + 'D' + _p)
for _b in _CSS_SHORT_BANDS:
    # 2-char CSS short codes:  band + orientation  (BZ, HN, EE…)
    for _o in ('Z', 'N', 'E'):
        ACCEPTED_CHANNELS.add(_b + _o)


def normalize_channel(chan) -> str | None:
    """
    Return the canonical channel code for *chan*, or None if unrecognized.

    Accepts up to 2 extra trailing characters (location code stuck onto the
    channel field): BHE00 → BHE, BHE0 → BHE, BZ00 → BZ.

    None means "not a known code" — callers keep such channels as-is
    (loaded, displayed, saved) rather than rejecting them.
    """
    c = str(chan or '').strip().upper()
    if not c:
        return None
    if c in ACCEPTED_CHANNELS:
        return c
    for n in (3, 2):                       # try 3-char codes before 2-char
        if n < len(c) <= n + 2 and c[:n] in ACCEPTED_CHANNELS:
            return c[:n]
    return None


# Semantic grouping for phase-selection UIs (combos render the group names
# as disabled section-header rows).  SEISMIC_PHASES below is the flat list
# that the rest of the code iterates — derived from the groups.
SEISMIC_PHASE_GROUPS = [
    ("Regional / direct",   ["P", "Pg", "Pn", "Pb", "S", "Sg", "Sn", "Sb"]),
    ("Depth phases",        ["pP", "sP", "pwP", "sS", "pS"]),
    ("Multiples / mantle",  ["PP", "PPP", "SS", "SSS", "PcP", "ScS"]),
    ("Core phases",         ["PKP", "PKIKP", "PKiKP", "SKS", "SKIKS"]),
    ("Surface / coda",      ["Lg", "Rg", "LQ", "LR"]),
    ("Converted",           ["SP", "PS", "PPS", "SPP"]),
    ("Hydroacoustic",       ["T"]),
    ("Other",               ["?"]),
]
SEISMIC_PHASES = [p for _, _ps in SEISMIC_PHASE_GROUPS for p in _ps]

INFRASOUND_PHASE_GROUPS = [
    ("Direct / tropospheric", ["I", "Itr", "Iw"]),   # direct, tropospheric, wind-coupled
    ("Stratospheric",         ["Is", "Iss"]),        # primary, secondary
    ("Thermospheric",         ["It"]),
    ("Other",                 ["Lq", "?"]),          # quasi-linear, unknown
]
INFRASOUND_PHASES = [p for _, _ps in INFRASOUND_PHASE_GROUPS for p in _ps]

# CSS 3.0 wfdisc datatype for SAC files (Pisces-compatible)
WFDISC_SAC_DATATYPE = "sac"

# Max pick undo depth
PICK_UNDO_MAX = 10

# ── Coastline / map layer URLs & cache paths ───────────────────────────────────
_COAST_URL = (
    "https://raw.githubusercontent.com/nvkelso/"
    "natural-earth-vector/master/geojson/ne_110m_land.geojson"
)
_COAST_CACHE = os.path.expanduser("~/.cache/gwv/ne_110m_land.geojson")

# Country + state/province boundary lines (Natural Earth 110m to match the
# 110m coastline resolution and keep downloads/drawing fast; 110m admin_1
# lines cover US states plus provinces of other large countries).
_BORDER_URL_COUNTRIES = (
    "https://raw.githubusercontent.com/nvkelso/"
    "natural-earth-vector/master/geojson/"
    "ne_110m_admin_0_boundary_lines_land.geojson"
)
_BORDER_CACHE_COUNTRIES = os.path.expanduser(
    "~/.cache/gwv/ne_110m_admin_0_boundary_lines_land.geojson")
_BORDER_URL_STATES = (
    "https://raw.githubusercontent.com/nvkelso/"
    "natural-earth-vector/master/geojson/"
    "ne_110m_admin_1_states_provinces_lines.geojson"
)
_BORDER_CACHE_STATES = os.path.expanduser(
    "~/.cache/gwv/ne_110m_admin_1_states_provinces_lines.geojson")

_MAP_LAYERS = {
    "Standard":    {"url": None, "cache": None},
}
