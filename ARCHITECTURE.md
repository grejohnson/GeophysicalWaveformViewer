# Geophysical Waveform Viewer (GWV) — Architecture & Implementation

> **Version:** 1.0.0
> **Author:** Gregory A. Johnson
> **Date:** December 2026
> **Status:** Active Development

---

## Design Principles

1. **CSS 3.0 compliance** — all analytical products (picks, origins, metadata) stored in a CSS 3.0 schema for interoperability with Antelope, SEISAN, and professional monitoring systems
2. **Format agnostic** — data loading is abstracted via a DataSource registry; new formats require only a subclass
3. **Single backend (SQLite)** — portable single-analyst work; PostgreSQL/Oracle are architectural targets but only SQLite has been implemented and tested
4. **File is ground truth** — user-provided site/sitechan files always override SAC header metadata
5. **Single database interface** — all DB operations go through `GWVDatabase` in `analysis/db.py`; no other module queries the database directly
6. **Single source of truth** — runtime-mutable state lives in `state.py`; domain mutations go through `actions.py` which emits typed signals; components react, never poll
7. **Modular and extensible** — each analysis engine is a pluggable module behind a common interface
8. **Cross-platform** — macOS, Windows, Linux; font choices work on all platforms (Arial, not Segoe UI)
9. **Light/dark theme** — all colors tokenized in `gwv/theme.py`; toggle via View menu, persisted to `~/.config/gwv/settings.json`

---

## Repository Structure

```
GWV/
├── README.md
├── ARCHITECTURE.md
├── REQUIREMENTS.md
├── INSTALL.md
├── CREDITS.md
├── LICENSE                     ← BSD 3-Clause
├── LICENSING.md                ← license note + third-party licenses
├── CONTRIBUTING.md             ← feedback via Issues; no outside code
├── CITATION.cff                ← software citation (GitHub "Cite this repository")
├── environment.yml             ← conda environment (recommended)
├── pyproject.toml              ← pip install
└── gwv/
    ├── __init__.py
    ├── __main__.py             ← entry: python -m gwv
    ├── app.py                  ← QApplication, main window, menus, signal wiring
    ├── constants.py            ← compile-time constants, channel/phase definitions
    ├── signals.py              ← cross-thread Qt signal bus (Signals class)
    ├── state.py                ← all runtime-mutable shared state
    ├── actions.py              ← emit-on-mutate setters for domain state
    ├── theme.py                ← light/dark color token system + bus.changed signal
    ├── dsp.py                  ← pure signal processing, no Qt
    ├── presets.py              ← filter preset load/save/dialog
    ├── predictions.py          ← TauP + celerity predicted arrival engine
    ├── trace_io.py             ← load_files, save_sac, clear_data (uses DataSource)
    ├── picks.py                ← click-to-pick, pick display, DB-backed pick state
    ├── datasources/
    │   ├── __init__.py         ← registry + auto-detect + register()
    │   ├── base.py             ← DataSource ABC
    │   ├── sac.py              ← SAC files
    │   ├── mseed.py            ← MiniSEED
    │   ├── asdf_source.py      ← ASDF/HDF5 (read + write)
    │   ├── wfdisc_source.py    ← CSS wfdisc flat file
    │   ├── wav.py              ← WAV audio
    │   ├── fdsn_client.py      ← make_fdsn_client(): the one FDSN client factory (no discovery)
    │   └── geocsv.py           ← GeoCSV (easter egg; not formally validated)
    ├── widgets/
    │   ├── axis.py             ← _MultiLineLeftAxis, _WheelViewBox
    │   ├── detachable.py       ← _DetachablePanel (tear-out/snap-back panels)
    │   ├── event_bar.py        ← horizontal multi-origin selector bar
    │   └── land_fill.py        ← _LandFillItem (map land fill polygons)
    ├── plot/
    │   ├── canvas.py           ← build_figure, refresh_traces, redraw, ensure_cached
    │   ├── cursors.py          ← ref line, dual cursor, crosshair, zoom, amp scale
    │   ├── export.py           ← canvas image export
    │   ├── info_ruler.py       ← _InfoRuler (station labels + amplitude scale)
    │   └── spectrogram.py      ← toggle_sgram, _update_spectrogram
    ├── location/
    │   ├── base.py             ← LocatorBase ABC + LocationResult dataclass
    │   └── geiger.py           ← Geiger L1/L2 locator with Tikhonov regularization
    ├── dialogs/
    │   ├── amplitude_dialog.py ← 9 calibrated amplitude measurement methods
    │   ├── autoamp.py          ← batch automatic amplitude measurement
    │   ├── autopick.py         ← multi-band STA/LTA + Maeda AIC automatic picker
    │   ├── array_analysis_dialog.py ← infrasound array diagnostics (CSDM, semblance, rose)
    │   ├── bulletin_dialog.py  ← ISC/FDSN/USGS ComCat bulletin import + channel availability
    │   ├── bulletin_compare.py ← side-by-side bulletin origin comparison
    │   ├── calib_check_dialog.py ← wfdisc.calib vs ncalib × calratio consistency check
    │   ├── correlate_dialog.py ← cross-correlation (Reference / Matrix), dendrogram families,
    │   │                          threshold pop-up, family-centre reference, family plots
    │   ├── first_motion_dialog.py ← first-motion polarities → double-couple mechanism
    │   ├── event_dialog.py     ← manual Set Event (lat/lon/time/depth)
    │   ├── export_dialog.py    ← Data ▸ Export CSS Tables… (fixed-width KB Core flat files)
    │   ├── fdsn_dialog.py      ← bulk FDSN waveform + StationXML download (non-modal;
    │   │                          All / Loaded / Unloaded stations; segment stitching)
    │   ├── fetch_coords_dialog.py ← FDSN Federator coordinate lookup (per-row approval)
    │   ├── fk_dialog.py        ← FK beamforming + Accept FK → arrival table
    │   ├── fk_trend_dialog.py  ← sliding-window FK trend (ObsPy array_processing)
    │   ├── hidden_traces_dialog.py ← Data ▸ Show Hidden Traces…
    │   ├── load_summary_dialog.py ← post-load summary + promote-to-project
    │   ├── location_dialog.py  ← Geiger iterative least-squares locator
    │   ├── magnitude_dialog.py ← network magnitude (VC mb / GR mB, MLE)
    │   ├── map_dialog.py       ← floating 2D/3D station+event map (zoom-tiered Natural
    │   │                          Earth layers, roads & places, ray paths, solutions
    │   │                          table with NSTA/NDEF, inset)
    │   ├── metadata_dialog.py  ← 4-group CSS table editor (see below)
    │   ├── pick_table_dialog.py← sortable pick table, CSV export
    │   ├── polarization_dialog.py ← 3-component covariance eigendecomposition
    │   ├── pol3c_ring_dialog.py ← 3C Polarization Ring: every 3C station's BAZ around the
    │   │                          origin, ring fit, Az def table (shared with Locate)
    │   ├── predictions_dialog.py  ← TauP + celerity phase selector
    │   ├── project_dialog.py   ← new/open/save/close project
    │   ├── response_dialog.py  ← per-station instrument response removal
    │   ├── shortcuts_dialog.py ← keyboard/mouse shortcuts reference
    │   └── psd_dialog.py       ← Welch PSD with seismic + infrasound noise models
    └── analysis/
        ├── __init__.py
        ├── db.py               ← GWVDatabase — sole DB interface
        ├── kbcore.py           ← CSS 3.0 SQLAlchemy ORM models (standalone, no Pisces runtime; 21 tables)
        ├── css_export.py       ← fixed-width CSS 3.0 / KB Core flat-file table writer
        ├── triad.py            ← pick-time array back-azimuth (hydro triads, mini-arrays) → arrival az/slow
        ├── pol3c.py            ← 3C polarization math: PCA BAZ, Wiechert slowness, Bartlett map, ring fit
        ├── project.py          ← Project create/open/close, project.json, trace_provenance.json
        ├── workcopy.py         ← SQLite working copy: session edits isolated until Save
        ├── metadata.py         ← site/sitechan flat file parsing and import
        ├── magnitudes.py       ← VC-1972 mb / GR-1956 mB curves, MLE network magnitude
        ├── css_response.py     ← CSS paz/fap response reader, CSS→ObsPy inventory, calib check
        ├── sacpz.py            ← SAC poles-and-zeros response reader
        ├── focal.py            ← focal mechanism storage, beachballs, USGS mechanism fetch
        ├── focmec.py           ← first-motion grid search (FOCMEC / FPFIT criteria), P/T axes
        ├── velmodel.py         ← local 1-D velocity models → TauP; CRUST1.0 / LITHO1.0 profiles
        └── feregion.py         ← Flinn-Engdahl region numbers/names (origin.grn, gregion)
```

---

## Layered Architecture

```
┌──────────────────────────────────────────────────────────────┐
│                     Presentation Layer                       │
│  PySide6 + PyQtGraph + gwv/theme.py                          │
│  Waveform canvas, picks, map, FK, polarization,              │
│  array analysis, spectrogram, PSD, response, info ruler      │
└─────────────────────────────┬────────────────────────────────┘
                              │  Qt signals / state.py / actions.py
┌─────────────────────────────▼────────────────────────────────┐
│                      Analysis Layer                          │
│  Geiger locator, FK beamforming, polarization,               │
│  PSD, amplitude, TauP/celerity predictions,                  │
│  bulletin import, FDSN download                              │
└─────────────────────────────┬────────────────────────────────┘
                              │  GWVDatabase interface
┌─────────────────────────────▼────────────────────────────────┐
│                       Data Layer                             │
│  DataSource registry (SAC, MiniSEED, ASDF/HDF5, wfdisc)     │
│                             +                                │
│  Standalone CSS 3.0 SQLAlchemy ORM (kbcore.py)               │
│  SQLite (implemented); PostgreSQL/Oracle (architectural)     │
│  CSS 3.0 (21 tables): wfdisc, arrival, assoc, origin,       │
│           origerr, event, netmag, stamag, amplitude,         │
│           detection, site, sitechan, sensor, instrument,     │
│           wftag, lastid, affiliation, network, gregion,      │
│           sregion, remark                                    │
└──────────────────────────────────────────────────────────────┘
```

---

## State Management and Signal Bus

Runtime-mutable state is centralized in `state.py` — plain Python containers, importable before Qt exists. No Qt objects are constructed at import time.

Domain mutations go through `actions.py` setters (e.g. `set_event()`, `set_filter()`), which update `state.py` and emit a typed signal (`set_event_quiet()` updates without emitting, for callers that sequence their own refresh). Components subscribe and react; nothing polls.

Cross-thread communication uses `signals.py` — a `QObject`-based hub. Background threads emit typed signals (`status`, `loaded`, `fk_done`, `psd_done`, etc.); GUI slots consume them on the main thread. `connect_until_closed()` auto-disconnects dialog subscriptions on close, preventing stale slot accumulation.

---

## Theme System

All colors are tokenized in `gwv/theme.py` — ~116 semantic tokens with `DARK` and `LIGHT` values. No hex literals appear anywhere else in the codebase.

```python
theme.get("FG_TEXT")          # hex string for current mode
theme.rgba("REGION_REF")      # (r, g, b, a) tuple
theme.qcolor("ACCENT")        # QColor instance
theme.hover("BG_INPUT")       # pre-blended hover color (solid, not alpha)
theme.set_theme("light")      # toggle; emits theme.bus.changed
theme.is_dark()               # bool
```

Toggle via **View → Light Mode**. Preference persisted to `~/.config/gwv/settings.json`. All dialogs re-style on `theme.bus.changed`.

---

## DataSource Abstraction

All data loading goes through the DataSource registry. New formats require only subclassing `DataSource` and calling `register()`. The rest of the application only ever sees ObsPy `Stream` objects.

### DataSource Base Class

```python
class DataSource:
    name        = ""     # display name in UI
    extensions  = []     # file extensions handled
    description = ""     # shown in file picker filter

    def can_read(self, path) -> bool: ...
    def read(self, path, **kwargs) -> Stream: ...
    def get_time_range(self, path) -> (UTCDateTime, UTCDateTime): ...
    def get_stations(self, path) -> list[tuple]: ...
```

### Built-in Sources

| Source | Formats | Notes |
|--------|---------|-------|
| `SACDataSource` | `.sac`, `.SAC`, `.s` | Primary workflow; SAC headers → CSS site/sitechan |
| `MiniSEEDDataSource` | `.mseed`, `.miniseed`, `.ms`, `.msd` | Single files or directories |
| `ASDFDataSource` | `.h5`, `.asdf` | Reads waveforms + embedded StationXML |
| `WfDiscDataSource` | `.wfdisc` | CSS wfdisc flat file; tolerant fixed-width parser |
| `WAVDataSource` | `.wav` | Audio WAV; start time/station from `YYYYMMDD_HHMMSS_<sta>.wav` filename, raw counts |
| `GeoCSVDataSource` | `.csv`, `.txt`, `.dat` | Not formally validated; present but undocumented |

ASDF export (Data menu) produces a standalone HDF5 file embedding waveforms, StationXML, and optionally QuakeML.

---

## Database Layer

### Backend Support

| Backend | Status | Notes |
|---------|--------|-------|
| SQLite | ✅ Implemented | `sqlite:///project.db` — single analyst, portable |
| PostgreSQL | 🔲 Architectural target | Multi-analyst ops center |
| Oracle | 🔲 Architectural target | Antelope-compatible enterprise |

All `db.py` methods are backend-agnostic via SQLAlchemy. Switching backends requires only changing the connection string in `project.json`.

### CSS 3.0 ORM

`kbcore.py` implements all CSS 3.0 tables as standalone SQLAlchemy ORM models — no runtime dependency on Pisces. Schema derived from Anderson et al. (1990) and MacCarthy and Rowe (2014).

One intentional deviation: the `UNIQUE(arid)` constraint on the `assoc` table is removed, retaining only `PRIMARY KEY (arid, orid)`. This allows one arrival to participate in multiple competing location hypotheses.

### Project Structure

```
MyProject/
├── project.json            ← project metadata + full session state
├── project.db              ← SQLite database (last SAVED state)
├── .project.db.work        ← working copy while the project is open (hidden)
├── trace_provenance.json   ← per-slot processing state for exact session restore
└── waveforms/              ← per-trace SAC files (one per wfdisc row)
    └── WVT.BHZ.20251010T124500.sac
```

**Working copy (`analysis/workcopy.py`).** Nothing done in a session changes the saved
project until Save Project:

- **Open** — `project.db` is copied (sqlite3 backup API) to `.project.db.work`; the
  session connects to the working copy only.
- **Save** — the working copy is backed up to a temp file beside `project.db`, then
  `os.replace()`d onto it — atomic, so a crash mid-save leaves the old `project.db` intact.
  The save prompt can list per-table added/changed/deleted rows first.
- **Close → Discard** — the working copy is deleted; the saved file is untouched.
- **Crash recovery** — a leftover working copy newer than `project.db` triggers a
  "Recover unsaved changes?" prompt on the next open.
- Remote (non-SQLite) databases cannot be copied; they write live, and the open dialog
  says so.
- **Unsaved-change tracking** counts only commits that actually wrote rows (INSERT /
  UPDATE / DELETE); read paths that end in an empty commit never mark the project dirty.

**Portability.** A project is a self-contained folder that can be copied or moved. A SQLite
project always opens its own `project.db`, whatever an older `project.json` recorded;
`project.json` stores `db_url` as `sqlite:///project.db` and `loaded_files` relative to the
folder. Absolute paths from older files that point into the folder they were saved in are
re-rooted on open; paths to data outside the project are left as they are.

**Hidden traces.** With a project open, `X` moves traces to `state["hidden_traces"]`: out of
the viewer, every tool and every export, but still written to wfdisc and provenance
(`"visible": false`) on save and restored hidden. The Metadata wfdisc Delete is the only
permanent removal (it also drops the loaded trace, so the next save cannot re-create the row).

### project.json Schema

```json
{
  "name":    "Lobelville_2025",
  "created": "2025-10-10",
  "author":  "Greg Johnson",
  "db_url":  "sqlite:///project.db",
  "session": {
    "freqmin": 1.2,
    "freqmax": 3.2,
    "normalize": false,
    "visible_lanes": 9,
    "velocity": 340.0,
    "remove_response": false,
    "resp_output": "VEL",
    "resp_stas": [],
    "loaded_files": ["waveforms/project.wfdisc"],
    "xlim": null,
    "scroll_pos": 0,
    "n_show": 9999,
    "event_lat": 35.921,
    "event_lon": -87.654,
    "event_time": 1728560871.0,
    "event_label": "Lobelville"
  }
}
```

### GWVDatabase Interface

```python
class GWVDatabase:
    # Connection
    def __init__(self, connection_string): ...
    def close(self): ...

    # Metadata
    def get_site(self, sta, time_utc): ...
    def get_sitechan(self, sta, chan, time_utc): ...
    def get_array_elements(self, refsta): ...
    def is_array(self, sta) -> bool: ...
    def has_min_metadata(self) -> bool: ...

    # Picks / arrivals
    def add_pick(self, sta, chan, time_utc, phase,
                 uncertainty, azimuth, delaz,
                 slow, delslo, amp, snr, auth): ...
    def update_pick(self, arid, **kwargs): ...
    def delete_pick(self, arid): ...
    def get_picks(self, sta, time_range, phase, orid): ...

    # Origins
    def add_origin(self, lat, lon, depth, time_utc, auth, etype): ...
    def update_origin(self, orid, **kwargs): ...
    def delete_origin(self, orid): ...
    def get_origins(self) -> list[dict]: ...

    # Association
    def associate(self, arid, orid, phase, timeres, azres, slores, wgt): ...
    def get_associated_picks(self, orid): ...

    # FK → arrival bridge
    def accept_fk_result(self, refsta, chan, time_utc,
                         azimuth, delaz, slow, delslo, snr): ...

    # Cascade delete
    def delete_associations(self, orid): ...
```

---

## CSS 3.0 Schema — Key Fields

### arrival table

| Field | Type | Description |
|-------|------|-------------|
| sta | str(6) | Station code |
| time | float | Epoch time of pick UTC |
| arid | int | Arrival ID, primary key |
| chan | str(8) | Channel code |
| iphase | str(8) | Phase: P, S, Pg, I, Iw, PKP, etc. |
| deltim | float | Pick uncertainty seconds |
| azimuth | float | Back-azimuth degrees (from FK) |
| delaz | float | Azimuth uncertainty |
| slow | float | Slowness s/km (from FK) |
| delslo | float | Slowness uncertainty |
| amp | float | Amplitude |
| auth | str(15) | GWV, GWV_FK |

### origin table

| Field | Type | Description |
|-------|------|-------------|
| lat | float | Latitude degrees |
| lon | float | Longitude degrees |
| depth | float | Depth km |
| time | float | Origin time epoch UTC |
| orid | int | Origin ID, primary key |
| evid | int | Event ID |
| auth | str(15) | Author / algorithm tag |
| algorithm | str(15) | e.g. Geiger-L1+BAZ(3) |

### origerr table

| Field | Type | Description |
|-------|------|-------------|
| orid | int | Foreign key → origin |
| smajax | float | Semi-major axis km |
| sminax | float | Semi-minor axis km |
| strike | float | Azimuth of the semi-major axis, degrees clockwise from north (0–180) |
| sdobs | float | Standard error of an arrival-time observation, s (time residuals only) |
| sdepth | float | Depth uncertainty km |
| stime | float | Origin time uncertainty s |
| conf | float | Confidence level (default 0.90) |

### site table

| Field | Description |
|-------|-------------|
| sta | Station code |
| ondate | Effective start YYYYDDD |
| offdate | Effective end (-1 = open) |
| lat | Latitude |
| lon | Longitude |
| elev | Elevation km |
| staname | Full station name |
| statype | ss=single sensor, ar=array |
| refsta | Reference/array station name |
| dnorth | Offset north km |
| deast | Offset east km |

### sitechan table

| Field | Description |
|-------|-------------|
| sta | Station code |
| chan | Channel code |
| ondate | Effective start YYYYDDD |
| hang | Horizontal orientation degrees |
| vang | Vertical angle from vertical |

---

## Metadata Dialog — Four Tab Groups

`dialogs/metadata_dialog.py` provides direct read/write access to all CSS 3.0 tables:

| Tab Group | Tables | Notes |
|-----------|--------|-------|
| Sensor Metadata | site, sitechan, sensor, instrument | Inline editing, cascade-aware delete |
| Data & Analysis | wfdisc, arrival, assoc, origin, origerr, event, netmag, stamag, amplitude | Dry-run cascade preview for wfdisc/arrival/assoc/origin/origerr |
| Trace Provenance | (read-only) | Per-slot source file, filter, response, scale, CRC32 checksum |
| Source Mechanism | focal_mechanisms.json | Nodal planes, scalar moment, beachball rendering via ObsPy |

Editing an origin row immediately synchronizes the canvas, map, and predicted-arrival overlays via the domain signal bus.
Epoch columns (arrival/detection/origin `time`, wfdisc `time`/`endtime`) are shown and edited
as UTC date-times; the database keeps CSS epoch seconds, and a row save writes the cached
full-precision values for every cell except the one edited.

**Cascade-delete rule:** origins and events are *never* pulled into a cascade by arrival or
wfdisc deletes — even if an origin loses its last assoc. Origins are deleted only when the
analyst deletes them directly (origin / origerr / event trigger).

---

## Array Handling

Arrays are identified via `site.refsta` (each element's site row names its array). The FK dialog groups loaded traces by their station's `site.refsta`; `GWVDatabase.get_array_elements(refsta)` returns the elements' sitechan rows.

**Rules:**
- FK/beamforming queries elements by `refsta`
- Accepted FK results write to the arrival table with `sta = REFSTA`
- Single sensors: `refsta = sta`
- `is_array()` drives UI — FK button enabled only for arrays
- Array centroid coordinates stored in the `site` row for the REFSTA entry

### FK → Arrival Table Bridge

```
sta      = REFSTA (e.g. TXAR)
chan      = SHZ
iphase   = I or P (analyst-selected)
time     = beam onset epoch
azimuth  = FK back-azimuth (degrees)
delaz    = FK azimuth uncertainty
slow     = FK slowness (s/km)
delslo   = FK slowness uncertainty
auth     = "GWV_FK"
```

---

## Predicted Arrivals

`predictions.py` computes per-station predicted arrival markers:

- **Seismic phases** — TauP (ObsPy/Crotwell et al. 1999) via configurable model (iasp91, ak135, prem); phases grouped by type in `predictions_dialog.py`
- **Infrasound phases** — Kulichkov celerity windows (shaded bands) or IDC-style range-bin celerities (tick markers); modes: Iw, Is, It
- **Group-velocity phases** — Lg, Rg, T at fixed group velocities
- **Ground-coupled airwave** — "I" phase at 0.33 km/s plotted on seismic channels
- **One arrival, one name** — TauP's generic `P` (`S`) is any downgoing P (S) ray, so at
  local/regional distances it is the same arrival as Pg/Pn (Sn); it is drawn only where it
  is a separate arrival (≥ 0.5 s / 0.9 s from Pg/Pn/Pb / Sn). AutoPick and the 3C ring use
  the same predictions; **First P** / **First S** pick the earliest arrival under its own
  name. The locator is unaffected (it asks TauP by each pick's own phase name).

Predictions update immediately on origin change via `origin_changed` signal.

---

## Event Location

`location/geiger.py` implements Geiger's iterative least-squares method with:

- **L1 and L2 norms** — L2 (damped least squares) and L1 (IRLS; Jeffreys 1932, Mendecki 1997)
- **Tikhonov regularization** — `(JᵀJ + λI)Δm = Jᵀr`; λ decays each iteration
- **Hybrid Jacobian** — origin-time partials analytic; depth partials from TauP ray parameter; horizontal partials finite-difference
- **Mixed phase sets** — seismic (TauP), infrasound (celerity), group-velocity phases in one run
- **Backtracking line search** — scale-free step control prevents overshoot
- **Best-RMS fallback** — returns best iterate if not converged
- **BAZ constraints** — optional back-azimuth residuals in the inversion (Mendecki)
- **Depth floor** — non-negative; auto-fixed if persistently negative
- **Confidence ellipse** — chi-squared scaling (2 DOF horizontal); normal distribution (1 DOF depth/time)
- **Covariance at the final hypocenter** — `C = σ²(JᵀJ)⁻¹` with σ² and JᵀJ rebuilt from the
  same weighted rows (times + bearings, deltim weights) at the solution; L1 reports the
  standard least-squares covariance (IRLS weights are not used, so near-perfect picks
  cannot collapse the ellipse). `sdobs` is the unweighted arrival-time RMS in seconds.
- **Algorithm tag** — e.g. `Geiger-L1+BAZ(3)` written to `origin.algorithm`

---

## Bulletin Downloader

`dialogs/bulletin_dialog.py` supports ISC, FDSN event services, and USGS ComCat/NEIC
(including NEIC CSV import and per-event phase-data fetch), with a three-phase flow:

1. **Metadata query** — `get_stations(level='channel')` for all pick/assoc stations (no waveform cap)
2. **Channel availability dialog** — per-event table with filters (Types, Net, Sta, Chan, Phase, Dist ≤, Picks ≥); smart defaults: instrument-H preferred over accelerometers, highest sample rate within instrument class, fast bands only
3. **Targeted download** — bulk request of exactly the checked channels; reports empty channels in confirmation popup

---

## Site / Sitechan Import Policy

| Condition | Behavior |
|-----------|----------|
| Same `sta + ondate` exists | Silent overwrite — file is ground truth |
| New `sta + ondate` not in DB | Insert automatically |
| No site/sitechan file provided | Fall back to SAC header stla/stlo/stel |
| SAC header has coordinates | Auto-build CSS site/sitechan rows on load |
| SAC header has no CMPAZ | `hang = -1` (unknown) — never a made-up 0°, which turns E/2 channels north |
| StationXML loaded (FDSN response fetch or file) | Orientation (hang/vang) and depth written into the sitechan row each loaded trace uses — session copy, kept on Save |
| FDSN / bulletin download | Channel azimuth/dip from the inventory stamped as CMPAZ/CMPINC before the rows are built |

---

## Co-located Sensors (Location Codes)

CSS has no location-code column. When a station has the same channel under more than one
location (IU.COLA.00 / .10, TA.POKR "" / 01), GWV packs the location into the 8-character
`chan` field — `BHZ00` — in **wfdisc** (on save) and **arrival** (`picks.arrival_chan`, on pick);
`wfdisc_source.split_chan_loc` splits it back. Single-location stations keep plain `BHZ`.
One rule in both directions: a known SEED code (`constants.ACCEPTED_CHANNELS`) plus a 1–2
character alphanumeric location (`BHZ00`, `BHZ1`, IMS `BDFH5`), or a 2-character CSS code plus a
2-character location (`BZ00`). The same helper moves a location glued onto a waveform file's
channel (`BHE00`) into `stats.location` on load (the file's own location wins, with a warning,
if they disagree), and external wfdisc rows keep their packed chan.

- Picks are matched to lanes, and the multi-event origin → lane map is built, per
  (station, packed channel), so each sensor keeps its own lanes and picks.
- AutoPick treats each NET.STA.LOC as its own sensor; its "already picked" checks compare
  location codes.
- Locate and First-Motion count a station once: per station and phase (wave) the location
  with the highest-SNR pick is used.
- Download caches (bulletin cart, FDSN) and SAC/wfdisc exports name files with the full
  NET.STA.LOC.CHAN plus the trace's start time (one channel can arrive in several
  segments), and the bulletin cart requests a blank location as FDSN `--` (not `*`).
  The on-demand trace reader never fills a lane from a different location or sample rate.

---

## Waveform Correlation

`dialogs/correlate_dialog.py` measures normalized cross-correlation (Pearson, ObsPy
`correlate_template`) inside the dual-cursor window, mapped per trace through the current
alignment (`_time_shift`).

- **Preparation** — each trace is demeaned, detrended, tapered and zero-phase band-passed on a
  padded span (cached per run), then the window is cut; pools that mix sample rates are brought
  to the lowest rate (decimate / Lanczos after the anti-alias band limit).
- **Pool** — the Station list has one entry per NET.STA.LOC.CHAN; each is independent.
- **Reference mode** — max CC, sub-sample lag (parabolic), z = (peak − median)/MAD of the CC
  function, least-squares relative amplitude, ΔM. Band scan ranks bands by the number of
  traces above a CC threshold.
- **Matrix mode** — all pairs; hierarchical clustering of D = 1 − CC (SciPy `linkage`, average /
  single / complete) with cophenetic correlation per method. The cut height defines families
  (≥ 2 members), colored identically on the tree, matrix strips, Results and Plots tabs; the
  Threshold pop-up plots cluster counts vs. cut height with its line bound to the cut.
- **Family centre** — medoid of the chosen family (highest mean CC to the other members).
- **Sort Viewer by CC** — by CC to the reference, or dendrogram order with temporary per-lane
  family colors (`canvas.set_lane_color_override`, cleared by View ▸ Color).

---

## First-Motion Mechanisms

`analysis/focmec.py` searches double-couple mechanisms over a strike / dip / rake grid using
FOCMEC conventions (C/D, SH L/R, SV F/B): FOCMEC criterion = fewest polarity errors, reported
solution nearest the mean P/T axes of the acceptable set; FPFIT criterion = quality- and
amplitude-weighted misfit. `dialogs/first_motion_dialog.py` gathers one first motion per station
and wave, computes takeoff angles for the picked phase with `analysis/velmodel.py` (TauP
built-ins, imported local 1-D models, or CRUST1.0 / LITHO1.0 profiles at the origin, cached in
`~/.cache/gwv`), reads auto polarities from the raw onset (SNR-gated; channel dip / negative
sensitivity / CSS `vang` = 180° flip the sign; horizontals rotated to R/T using station
azimuths), and stores accepted solutions in `focal_mechanisms.json` with their polarity set.

---

## Station Map Layers

`dialogs/map_dialog.py` draws Natural Earth layers with `widgets/land_fill.py`:

| View span | Land / coastline / boundaries |
|-----------|-------------------------------|
| > 60° | 110m (always loaded; the base) |
| 15–60° | 50m |
| ≤ 15° | 10m |

Finer tiers and the Roads & Places overlay (10m roads, populated places — labels thinned by
the view's equivalent web-map zoom using Natural Earth `min_zoom`) are fetched once into
`~/.cache/gwv` (atomic write) and cropped to the view about 300 ms after a pan/zoom settles. A
fetch that fails for any reason leaves that layer unavailable for the session and the next
coarser layer is drawn — there is no connectivity probing. The map plot uses the raster paint
engine (`useOpenGL(False)`): the app-wide OpenGL viewport mis-fills the large 10m land
polygons.

---

## Performance

- **Lazy per-lane caching** — only visible lanes are filtered and rendered; cache key = `(slot_id, fmin, fmax, filter_poles, filter_causal, remove_response, output_unit)`
- **Min/max envelope decimation** — traces downsampled to canvas pixel width, preserving amplitude extrema at any zoom
- **Debounced zoom callbacks** — ~50 ms debounce prevents event-queue flooding
- **Per-slot filter overrides** — selected traces can carry independent filter settings alongside the global filter
- **Background threads** — all file I/O and FDSN downloads run on Python `threading.Thread`; main GUI thread never blocked

---

## Dependencies

### Required

Version pins live in `environment.yml` (conda, authoritative) and `pyproject.toml` (pip).
Core stack: PySide6, pyqtgraph, obspy, numpy, scipy, sqlalchemy (≥2.0), matplotlib, pyasdf.

### Runtime Environment

```bash
conda activate gwv
python -m gwv

# Debug mode
GWV_DEBUG=5 python -m gwv

# Linux/Wayland (auto-detected; requires libxcb-cursor0)
sudo apt install libxcb-cursor0
```

