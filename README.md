# Geophysical Waveform Viewer (GWV) - An Analyst Workstation

> **Desktop analyst workstation for geophysical waveform data** — seismic, infrasound,
> hydroacoustic, audio (*.wav), and any format ObsPy can read.
> Built on ObsPy, PyQtGraph, PySide6, and a native CSS 3.0 database backend.

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)

---

## Overview

GWV is a desktop application for interactive analysis of geophysical waveform data: seismic,
infrasound and hydroacoustic recordings, audio (`.wav`), and any other format ObsPy can read.
It combines a
waveform record section with a CSS 3.0 database, a station map, FK beamforming, PSD
estimation, event location, amplitude measurement, 3-component polarization analysis,
infrasound array analysis, waveform cross-correlation and family clustering, first-motion
focal mechanisms, and a complete phase-picking workflow.

---

## Features

### Waveform Display
- Multi-lane record section rendered with PyQtGraph
- Sort traces by station, distance from the event origin, channel, location code, or data
  type (seismic / infrasound) — the channel, location and data-type sorts use distance as the
  second key
- Traces never draw outside their lane (Amp+ clips at the lane edge), and when zoomed in
  each lane is centred on the data on screen, so slow drift never pushes a trace out of view
- Relative amplitude (common scale within seismic / infrasound groups) or per-trace normalisation
- Per-trace amplitude scaling via Ctrl+scroll wheel
- Box zoom with right-click / middle-click zoom history (undo stack)
- Dual-cursor time window with duration display for FK / PSD selection
- Reference line cursor with UTC time readout
- Crosshair with live amplitude readout
- Spectrogram panel (STFT, detachable, with interactive time-region cursor)
- Cut data to dual-cursor window (Data menu)
- Configurable bandpass filter with preset library (JSON-persisted)
- Causal / zero-phase filter toggle with adjustable pole count (1-10)
- Multiple waveform colour palettes
- Align Absolute (UTC) / Align Relative (t=0) view modes
- Trace selection (click, Ctrl+click, Ctrl+drag, Shift+click range)
- Hide selected traces (`X`): with a project open they stay in the project, are left out of
  every tool and export, and **Data ▸ Show Hidden Traces…** brings them back
- Temporary lane colors: Correlate's dendrogram sort colors lanes by waveform family until
  a palette is chosen in **View ▸ Color**

### Data Loading
- **SAC** (`.sac`, `.SAC`, `.s`) — head-only fast scan with on-demand full read
- **MiniSEED** (`.mseed`, `.miniseed`, `.ms`, `.msd`)
- **CSS wfdisc flat files** (`.wfdisc`) pointing to SAC or binary waveforms
- **WAV audio** (`.wav`) — start time / station recovered from `YYYYMMDD_HHMMSS_<sta>.wav` filename convention
- **ASDF / HDF5** (`.h5`, `.asdf`) — via pyasdf
- **FDSN web services** — bulk download from IRIS/EarthScope, GEOFON, ORFEUS, GFZ, and others.
  **EIDA** reaches every European node in one request (station lists are shared between data
  centers, waveforms are not — EarthScope lists European stations it does not serve).
  - **Stations**: All, Loaded (e.g. add the horizontals to loaded verticals), or Unloaded
    (skip what is already loaded)
  - Pre/post window in seconds, up to 1 day (86 400 s) each side of the origin
  - A channel the server returns in several segments (EarthScope splits at 00:00 UTC) is
    joined into one trace when the pieces overlap with identical samples or are ≤ 3 samples
    apart; real gaps and overlaps with conflicting samples stay separate and are logged
  - Channel orientation (azimuth/dip) from the station metadata is written with the data
  - Busy or unavailable servers (HTTP 503/504) are retried after 30 s and 60 s; if the server
    stays down the download stops, the bulletin is kept, and GWV says so
  - **EarthScope download limits** (since Dec 2026): without an EarthScope account, waveform
    downloads are limited to 1 GB per day per IP address (shared with everyone on the same
    network); over the limit the server answers HTTP 429 and blocks downloads until the top of
    the hour or midnight UTC, and GWV reports it. GWV does not yet sign in to EarthScope
    (signed-in users get 1 TB/day); station metadata and searches are not limited
- **ISC, FDSN, and USGS ComCat/NEIC event bulletins** — download phase picks and origins
  directly with configurable pre/post time windows; NEIC CSV import; Bulletin Compare
  dialog for side-by-side origin comparison. Waveform downloads keep each sensor's location
  code (co-located sensors such as IU.COLA.00 / .10 stay separate)
- Append mode: load additional datasets into an existing session without discarding existing data
- **Fetch Missing Coordinates** — FDSN Federator (routing service) lookup for loaded traces
  with no coordinates; per-row approval writes proper CSS site + sitechan rows

### CSS 3.0 Database
- Full CSS 3.0 table suite via standalone SQLAlchemy ORM models (no external dependency):
  `site`, `sitechan`, `sensor`, `instrument`, `wfdisc`, `arrival`, `assoc`,
  `origin`, `origerr`, `event`, `netmag`, `stamag`, `amplitude`, `detection`, `lastid`,
  `affiliation`, `network`, `gregion`, `sregion`, `remark`, `wftag` (21 tables)
- SQLite backend (connection string in `project.json` supports remote DBs)
- CSS flat-file import: token-based parsers for `site`, `sitechan`, `sensor`, `instrument`,
  `arrival`, `origin`, `event`, `assoc`, `origerr`, `netmag`, `stamag`, `amplitude`; wfdisc
  column-position parser with non-standard-width tolerance. Every id from a file (arid, orid,
  evid, magid, ampid, chanid, inid) is renumbered into the project and every link between the
  file's tables is carried over, so datasets that each number their ids from 1 never collide
- CSS Metadata dialog: four tab groups (Sensor Metadata, Data & Analysis, Trace Provenance,
  Source Mechanism) with inline editing, cascade-delete preview, preferred origin selection,
  and per-table Add / Delete / Reload controls
- Re-importing the same dataset changes nothing (rows matched on natural keys, e.g. an
  arrival on sta + chan + time + phase)
- Co-located sensors: when a station has a channel under more than one location code, the
  location is packed into `arrival.chan` / `wfdisc.chan` (`BHZ00`, `BHZ10`, IMS-style `BDFH5`) so
  each sensor keeps its own picks and waveforms; waveform files whose channel code has the
  location glued on (`BHE00`) load as channel `BHE`, location `00`
- Flinn-Engdahl regions: `origin.grn` and the `gregion` table are filled automatically; region
  names show in the window title, Event Bar, map Solutions table and locator results
- wfdisc `time` / `endtime` (like arrival, detection and origin times) are shown and edited as
  UTC date-times in the Metadata dialog and stored as CSS epoch seconds
- **Check CSS Calibration** (Analyze menu): compares each wfdisc `calib` with the
  calibration implied by the sensor + instrument tables (`ncalib × calratio`, carried to
  `calper` through the response shape) and lists disagreements per sensor epoch; the analyst
  chooses "Keep tables" or "Use wfdisc.calib" (updates `sensor.calratio`). Placeholder
  rows (`calib` = 1.0 or ≤ 0) are skipped and counted. Nothing is written until Apply.

### Phase Picking
- DB-backed arrivals with pick markers (white pole + flag label)
- Click to place, drag to move, right-click to edit/delete
- Ctrl+Z undo (10-deep stack)
- Auto-associate toggle (`A` key): new picks link automatically to the active origin
- Association-colored pick backgrounds (yellow = active origin, blue = other origin, red = unassociated)
- Pick Table dialog: sortable, click-to-jump, CSV export
- Phase labels from configurable phase groups (seismic + infrasound)
- Custom phase creation
- First-motion polarity on Set Phase / Edit Pick (FOCMEC conventions; stored in `arrival.fm`)
- A pick made while an origin is active belongs to that origin (the right-click menu's
  Associate / Unassociate shortcuts also target it; other origins via submenus)
- Right-click **Time defining for ORID:N** — untick to keep the pick's time out of that
  location (`assoc.timedef 'n'`); the Locate dialog opens with it unchecked

### Amplitude Measurement
- Nine measurement methods, all in physical units (response removed via per-method prefilter):
  - **Seismic**: A5/2 half peak-to-peak (mb, IDC), Lg 3rd-largest swing (Nuttli 1973 sustained-maximum amplitude),
    broadband velocity peak (mB, IASPEI), Wood-Anderson peak (ML), peak ground velocity,
    peak-to-peak velocity, peak displacement
  - **Infrasound**: Pressure Peak (Pa), RMS Pressure (Pa)
- Zero-crossing period estimation, SNR computation, per-method default measurement windows
- Filter-gain correction when the measurement band clips the passband edge
- **AutoAmp**: batch automatic amplitude measurement over all associated picks
- Results stored in CSS `amplitude` table

### Magnitude Estimation
- Network mb via Veith-Clawson (1972) P-wave magnitude curves (A5/2, zero-to-peak)
- Broadband mB via Gutenberg-Richter (1956) with Vmax measurements
- MLE network mean (Ringdal 1976) with Student-t confidence and prediction bands
- Distance-gated station selection, outlier flagging, amp-Q distance residual plot
- Results stored in CSS `netmag` / `stamag` tables

### Automatic Picking
- **AutoPick**: multi-band STA/LTA detector (6 bands, 0.5–9 Hz) with MAD-adaptive
  thresholds, TauP/group-velocity search windows, and Maeda AIC onset refinement
- SNR-scaled pick uncertainty (deltim); auth-tagged `AutoPick` — analyst picks never touched
- Scoped runs: all stations or selection; picks land on a new same-hypocenter origin by default
- **Stations** dropdown: every sensor (one pick per NET.STA.LOC per event) or a single
  NET.STA.LOC.CHAN; "already picked" checks are per sensor, so co-located sensors each get a pick
- **First P** (default) / **First S**: one pick per station — the earliest P (S) arrival
  predicted at that distance, stored under its own name (Pg / Pn / P; Lg ≡ Sg / Sn / S).
  First S only considers S arrivals after the first P, using TauP's depth-aware crustal S
- Physical limits: a phase is only picked where it can be observed (distance and depth
  rules, crossovers, P windows end before S) — see REQUIREMENTS.md
- Never stores a second pick on an onset already picked under another name (e.g. an old
  `P` and a new `Pn` at the same time), which Locate would otherwise count twice


### Correlation
- **Correlate dialog**: normalized cross-correlation within the dual-cursor window —
  Reference mode (one trace vs all, with lag, peak quality, relative amplitude / ΔM) or
  Matrix mode (all pairs); optional band scan ranks candidate bands
- Pools one sensor channel at a time (NET.STA.LOC.CHAN); mixed sample rates are resampled to
  the lowest rate; each trace is filtered on a padded span before the window is cut
- **Dendrogram**: hierarchical clustering of 1 − CC (Average / Single / Complete linkage)
  with a draggable cut, family colors on branches, zoom with label thinning, and a
  **Threshold…** pop-up (clusters vs. cut height, synced with the cut; cophenetic correlation
  of each linkage)
- **Use family centre as reference**: the family medoid (highest mean CC to the others)
- Results: Max CC vs origin time; Plots: lag histogram, CC vs magnitude, and local
  hour-of-day (time zone with daylight saving), all colored/stacked by family
- **Sort Viewer by CC**: by CC to the reference, or (Matrix/Dendrogram tab) in dendrogram
  order with family-colored lanes
- **Align on Pick** / **Align by Lag**: time-align traces on a common phase pick, then on the
  measured lags. **First P** aligns each trace on its earliest P-type pick (P / Pn / Pg / Pb);
  a lane without its own pick follows its station's picked channel

#### How the correlation is computed

1. **Window and pool.** The analyst places the dual-cursor window; it is applied to each trace
   in the current alignment (absolute UTC, relative, or Align on Pick). The pool is one sensor
   channel (NET.STA.LOC.CHAN), the viewer selection, or the reference's NET.LOC.CHAN group.
2. **Pre-processing.** Each trace is demeaned, linearly detrended, cosine-tapered (5 %) and
   band-passed (4-pole Butterworth, zero phase) on a span padded beyond the window, and *then*
   cut to the window — so every window carries the same filter response. Pools that mix sample
   rates are brought to the lowest rate (band-limited first, then decimated/interpolated).
   The reference window is the template *x*; each target window *y* is padded by ± the
   maximum lag *L* so the template can slide.
3. **Normalized cross-correlation** (Pearson correlation at each shift τ, via ObsPy
   `correlate_template`):

   CC(τ) = Σ (xᵢ − x̄)(yᵢ₊τ − ȳτ) / √[ Σ (xᵢ − x̄)² · Σ (yᵢ₊τ − ȳτ)² ]

   where *x̄* is the template mean and *ȳτ* the mean of the target samples under the template at
   shift τ. CC ranges −1 … 1; 1 = identical waveform shape (amplitude does not matter).
4. **Peak, lag, and sub-sample refinement.** Max CC is the largest CC(τ) for |τ| ≤ *L*. Its
   position is refined by fitting a parabola through the peak sample and its two neighbours,
   giving a lag finer than one sample. **Lag** = seconds the target is *late* relative to the
   reference (positive = later). A lag at the edge of the ±*L* search is not trustworthy.
5. **Peak quality z** = (peak CC − median CC) / (1.4826 × MAD), where MAD is the median absolute
   deviation of the whole CC function (1.4826 scales it to a standard deviation). High z = a
   sharp, believable peak; low z = the peak barely stands above the background correlation.
6. **Relative amplitude and ΔM.** With the target shifted by its lag, the least-squares scale
   factor that best maps the reference onto it is RelAmp = Σ xᵢyᵢ / Σ xᵢ². ΔM = log₁₀(RelAmp) is
   the relative magnitude (same station, same path, so ΔM ≈ magnitude difference).
7. **Band scan.** The same reference run is repeated for each listed band; bands are ranked by
   the number of traces with CC ≥ the chosen threshold, ties broken by the median CC of those
   traces. The View list switches between the bands' results.
8. **Matrix mode.** Every pair is correlated the same way (template *i* against padded target
   *j*), giving an N × N matrix of max CC. Pairs that cannot be computed are treated as
   maximally dissimilar.
9. **Hierarchical clustering (dendrogram).** Distances are D = 1 − CC. Groups are merged
   bottom-up (SciPy `linkage`) by one of three rules for the distance between two groups:
   - **Average (UPGMA, default)** — mean of all pairwise distances between their members;
   - **Single** — the *closest* pair (intuitive, but can chain dissimilar events together);
   - **Complete** — the *farthest* pair (tight, conservative families).

   The **cophenetic distance** of two traces is the height at which they first join in the
   tree; the **cophenetic correlation** (Pearson correlation between the cophenetic and the
   actual 1 − CC distances) measures how faithfully each linkage's tree represents the data —
   the Threshold pop-up shows it for all three.
10. **Families and the cut.** Cutting the tree at height *d* splits it into clusters; clusters with
    ≥ 2 members are **families** (for average linkage: mean CC between merged groups ≥ 1 − *d*).
    The Threshold pop-up plots the number of clusters and families against *d* — the knee,
    where the count stops dropping fast, is a natural cut.
11. **Family centre.** The medoid: the family member with the highest mean CC to all other
    members — a real trace, used as the reference for a clean family run.
12. **Align by Lag** adds each trace's measured lag to its display time shift, so re-correlating
    should collapse the lags to ≈ 0. **Sort Viewer by CC** orders lanes by CC to the reference, or
    in dendrogram order with family colors.

### Array Azimuth at Pick Time
- Back-azimuth and slowness measured at a pick via small-aperture FK (hydroacoustic triads,
  mini-arrays); writes CSS `azimuth` / `delaz` / `slow` / `delslo` on the arrival

### Polarization Analysis (3C Seismic)
- Eigenvalue decomposition: rectilinearity, planarity, back-azimuth, incidence angle
- Five time-series panels: total amplitude envelope, radial projection, rectilinearity, planarity, incidence angle
- Three hodograms (N-E, Z-N, Z-E) with principal axis overlay and sliding window animation
- 180-degree BAZ ambiguity resolution with first-motion hint
- Orientation correction using hang/vang metadata (automatic for 1/2 channels)
- Optional 3D particle motion view (separate OpenGL window)
- Collapsible panel toggles
- Accept BAZ writes to arrival table

### 3C Polarization Ring
- **Analyze ▸ 3C Polarization Ring…**: the polarization back-azimuth of every loaded 3C
  station at once, each drawn as an FK-style slowness panel placed around the origin at the
  station's true azimuth — if the azimuths are right, every panel points at the centre
- Free-surface (Wiechert) slowness from the incidence angle; SNR = signal rms over the 5 s of
  pre-pick noise in the same band; low-SNR stations are drawn faded and not fitted
- Inner dot ring: a polar grid (1° in azimuth, distance outward, log when far/near exceeds a
  set ratio); each station's dot is coloured by how well its motion points at the origin
- Network fit of residual vs azimuth: orientation bias *c* and an origin shift, with flip
  (|residual| > 90°) and outlier flags
- **First P** phase choice (default) uses each station's first P under whatever name it has
- Per-station window/band (**Recompute station**, saved per STA.LOC | band | phase);
  optional **Search bands & windows** (25 bands × window lengths, ranked by SNR). On local
  events a fixed window starting at the pick (e.g. 0–1 s) has done better than the search:
  later converted phases carry high SNR but reverse the azimuth
- **Az def** table: the same `assoc.azdef` flag as the Locate dialog; AutoPick of unpicked
  stations (time not defining); provenance written to the arrival remark

### Array Analysis (Infrasound)
- Trace velocity vs time (sliding-window FK)
- Coherence matrix eigenvalues vs frequency (CSDM)
- Waveform semblance vs time (Neidell-Taner with empirical noise floor normalization)
- Azimuthal power rose diagram (polar beamforming profile)
- Stacked array element waveform display
- Pre-computed time-varying FK for smooth animation
- Adaptive parameters based on data duration and sample rate
- Accept BAZ writes FK result to arrival table
- Auto-discovery of infrasound arrays via refsta grouping

### First-Motion Focal Mechanisms
- **Analyze ▸ First-Motion Mechanism…**: double-couple grid search over P (and SH/SV)
  polarities — FOCMEC criterion (acceptable set, reported solution nearest its mean) or FPFIT
- Takeoff angles from the picked phase (Pg/Pn/Sg/Sn) through a choice of velocity models:
  TauP built-ins, imported local 1-D models (model96, NonLinLoc, tvel/nd, VELEST, …, taggable
  by Flinn-Engdahl region), or CRUST1.0 / LITHO1.0 profiles at the origin
- Auto polarity from the raw onset (SNR-gated), per-row waveform strips, SH/SV read on
  rotated T/R components, station orientation and reversed-polarity metadata honored
- Beachball with P/T axes, velocity-model panel, reference mechanism overlay; FOCMEC
  input import/export; accepted solutions stored with their exact polarity set; USGS
  moment tensors/mechanisms can be fetched for comparison

### Event Location
- **Geiger's iterative** locator (seismic TauP + infrasound celerity + group velocity); TauP built-ins or imported local 1-D velocity models
- L2 damped least squares and L1 IRLS norms; optional back-azimuth constraints (Mendecki)
- Mixed-phenomenology picks supported in a single location run
- Adaptive damping, backtracking line search, automatic depth floor at 0 km
- Full CSS `origerr` covariance output (smajax, sminax, strike, sdepth, stime, sdobs)
- 1-sigma and 95% confidence error ellipses on the map
- Co-located sensors count once: per station and phase, the location with the highest-SNR
  pick is used (named in the result)

### Station Map
- Equirectangular map with Natural Earth land, coastlines, country and state/province
  boundaries — 110m worldwide, switching to 50m and 10m as you zoom in (downloaded once and
  cached; if a finer file can't be fetched, the next coarser one is used)
- **Roads & Places** overlay: major highways and populated-place names (light gray on the
  map, black on the inset), labels thinned by zoom
- Tiling map — coastlines, stations, and event markers repeat at +/-360 longitude
- One symbol and label per station; Solutions table (origins + locator results) with
  NSTA (stations with a defining phase), NDEF (time-defining phases), Flinn-Engdahl region,
  reference (gold) star, and 95% ellipses. The table sizes itself to its rows (at most half
  the window); the divider can still be dragged
- **Rays**: great-circle paths from the origin to the associated stations or to all stations
- **ORID Labels** toggle and **★ Stars** menu (size, fill, outline; a separate **Reference ★**
  submenu for the gold star) — applied to the main map and the relocation inset alike
- Distance/azimuth measurement tool: great-circle ring + azimuth line
- Station filter (show/hide individual stations)
- Preview markers with error ellipses from location results

### FK & Spectral Analysis
- **FK beamforming**: Bartlett with two-pass coarse-fine grid;
  confidence ellipses on slowness map; Accept FK writes beam direction to DB
- **PSD**: power spectral density with Peterson NLNM/NHNM (seismic) and
  Bowman 2005 / Marty 2019 noise models (infrasound)
- **FK trend**: trace FK results over time
- **Instrument response**: per-station removal with response curve display;
  supports VEL / DISP / ACC / PRESSURE output units; StationXML via FDSN or file. Loading
  StationXML also writes each loaded channel's orientation and depth into `sitechan`
  (session copy — kept on Save Project), so 3C rotation works without a re-download
- **Predicted arrivals**: TauP seismic phases (iasp91 / ak135 / prem or an imported local 1-D model) and infrasound
  celerity models (Kulichkov windows, IDC-style range-bin celerities). TauP's generic `P` / `S`
  are shown only where they are a separate arrival (e.g. the upper-mantle P beyond ~15°);
  where they coincide with Pg / Pn (Sn) only those names are drawn
- **Spectrogram**: STFT panel with interactive time-window cursor and colourmap selection
- **Focal mechanisms**: storage in `focal_mechanisms.json` (several per origin), beachball
  rendering via ObsPy

### Project Management
- Project = a directory with `project.json` (session state), `project.db` (SQLite CSS DB),
  and a `waveforms/` subdirectory
- Waveform storage: SAC + wfdisc (default) or ASDF/HDF5 (single `.h5` file)
- Save / Open / Close project with full session restore (filter, scroll, event origin, picks)
- **Nothing changes the saved project until Save Project.** On open, `project.db` is copied
  to a hidden working copy (`.project.db.work`) and the session writes only to that copy.
  Save replaces `project.db` atomically (a crash mid-save leaves the old file intact) and
  can show a summary of changes first; Close → Discard throws the session's edits away.
  If GWV exits abnormally, the next open offers to recover the unsaved changes.
  (Remote-database projects write immediately; GWV says so on open.)
- Projects are portable: copy or move the folder anywhere — `project.json` stores paths
  relative to the folder, and a SQLite project always uses its own `project.db`
- Only real edits mark a project as changed (opening and browsing never prompts to discard)
- Permanent removal of a trace from a project: delete its row on the Metadata wfdisc tab
- Session CSS data (loaded without a project) is promoted to the DB when a project is created
- Multi-origin session: horizontal Event Bar lets analysts switch between origins
- Trace provenance tracking for reliable project restore

### Export
- SAC files (one per trace)
- CSS wfdisc flat file + SAC files
- **CSS 3.0 flat-file tables** (Data ▸ Export CSS Tables…) — fixed-width KB Core format
  (`<basename>.origin`, `.arrival`, `.detection`, …) with per-table selection; SeaTools-readable
- ASDF / HDF5 (single file with waveforms, metadata, and event info)
- Pick table CSV export
- All status messages logged to `gwv.log`

---

## Installation

See [INSTALL.md](INSTALL.md) for detailed installation instructions (macOS, Linux, Windows).

---

## Quick Start

```bash
# Launch GWV
python -m gwv

# Launch with debug output
GWV_DEBUG=1 python -m gwv
```

1. Click **Load Files** and select one or more SAC, MiniSEED, wfdisc, or ASDF files.
2. Click **Set/Load Origin(s)** to set the event origin (lat/lon/time/depth) for distance sorting.
3. Enter **Low** and **High (Hz)** (or pick a filter preset) and click **Apply** to band-pass filter.
4. Press **P** to enter pick mode; left-click on a trace to place a phase pick.
5. Click **Project -> Save Project** to persist all data.

---

## Keyboard Shortcuts

| Key / Action | Description |
|---|---|
| `L` | Toggle movable reference cursor (yellow dashed line, UTC readout) |
| `D` | Toggle dual time-window cursor (green region with duration display) |
| `C` | Toggle crosshair with live amplitude readout |
| `P` | Toggle pick mode |
| `A` | Toggle auto-associate (new picks link to active origin) |
| `Ctrl+Z` | Undo last pick |
| `W` | Toggle pick-uncertainty (deltim) bands |
| `K` | Predicted-arrivals phase selector |
| `F` | Cycle filter presets |
| `X` | Hide selected trace(s) from view (project open: kept in the project) |
| `Shift+C` | Copy the selected trace to a new lane |
| `T` | Zoom to the selected trace(s)' full extent |
| `Shift+↑` / `Shift+↓` | Extend the trace selection one lane |
| `Esc` | Clear trace selection |
| `Ctrl+Shift+S` | High-resolution capture of the active window |
| `+` / `=` | Increase waveform amplitude (global) |
| `-` | Decrease waveform amplitude (global) |
| Scroll wheel | Scroll traces up / down |
| `Ctrl` + scroll | Adjust amplitude of the trace under the cursor |
| Middle-click | Undo last zoom |
| Middle-drag | Box-zoom to dragged region |
| `Ctrl` + left-click | Add / remove trace from selection |
| `Ctrl` + left-drag | Rubber-band select multiple trace lanes |
| `Shift` + left-click | Range select from anchor to clicked trace |

---

## Platform Notes

See [INSTALL.md](INSTALL.md) for platform-specific notes (Linux/Wayland, macOS Intel OpenGL, Windows).

---

## Dependencies

| Package | Purpose |
|---|---|
| `PySide6` | GUI framework (LGPL) |
| `pyqtgraph` | High-performance waveform and map rendering |
| `obspy` | Seismic data I/O, instrument response, TauP, FDSN client |
| `sqlalchemy` | Database ORM for CSS 3.0 tables |
| `numpy` | Array processing |
| `scipy` | Signal processing (FK, PSD, spectrogram, filtering) |
| `matplotlib` | Focal mechanism beachballs (Agg backend) |
| `pyasdf` | ASDF/HDF5 waveform I/O (optional) |

See `environment.yml` for the conda environment (recommended) or `pyproject.toml` for pip.

---

## Project Structure

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full annotated repository tree, module
responsibilities, and design principles (single source of truth, signal bus, pure DSP layer).

---

## Data Format Support

### Reading
| Format | Extension(s) | Notes |
|---|---|---|
| SAC | `.sac`, `.SAC`, `.s` | Head-only fast scan; full read on demand |
| MiniSEED | `.mseed`, `.miniseed`, `.ms`, `.msd` | |
| CSS wfdisc | `.wfdisc` | Points to SAC or binary `.w` files |
| WAV audio | `.wav` | Timing/station from `YYYYMMDD_HHMMSS_<sta>.wav` filename; raw counts (no response) |
| ASDF / HDF5 | `.h5`, `.asdf` | Via pyasdf; reads all waveforms and embedded StationXML |
| FDSN web | — | ObsPy FDSN client; multiple data centers |
| ISC bulletin | — | Phase picks + origins via ObsPy ISC client |

### CSS Flat Files (companion import)
`site`, `sitechan`, `sensor`, `instrument`, `arrival`, `origin`, `event`, `assoc`,
`origerr`, `netmag`, `stamag`, `amplitude` (token-based parsers; tolerant of non-standard
column widths)

**Name CSS files `<prefix>.<table>`** (`2017apr03.origin`, `2017apr03.assoc`,
`2017apr03.wfdisc`, …). A dataset is one folder + one prefix, and the links between its
tables (assoc → arrival / origin, stamag → netmag, …) are only kept within that dataset. Files
named any other way (e.g. `arrivals_2020.dat`) are each imported on their own, so their
cross-table references are skipped (a warning lists how many). Loading `A.wfdisc` brings in
the `A.*` tables next to it; other datasets in that folder contribute only their station
tables (`site`, `sitechan`, `sensor`, `instrument`) — import their events with
Data → Import Metadata.

Instrument response files referenced by `instrument.dir/dfile` (IDC/CSS `paz` and `fap`
blocks, including SeaTools-style STPZ files) are read to build responses. Per CSS
convention the file supplies only the response *shape*; the absolute gain comes from
`instrument.ncalib` (at `ncalper`) × `sensor.calratio`. `wfdisc.calib` is never applied
to the data.

### Writing
| Format | Description |
|---|---|
| SAC | One file per trace |
| CSS wfdisc + SAC | Flat-file catalog pointing to SAC files |
| CSS 3.0 flat-file tables | Fixed-width KB Core export (`.origin`, `.arrival`, `.detection`, …) |
| ASDF / HDF5 | Single file with waveforms, StationXML, and QuakeML |
| CSV | Pick table export |
| SQLite | CSS 3.0 database (project.db) |

---

## Known Bugs

* Band/window search in the 3C Polarization Ring ranks by SNR and can choose a window
  that includes later converted phases; prefer a fixed window starting at the pick for
  local events.

---

## Architecture Notes

Design principles (single source of truth in `state.py`, Qt signal bus in `signals.py`,
side-effect-free DSP in `dsp.py`) are documented in [ARCHITECTURE.md](ARCHITECTURE.md),
with hard constraints in [REQUIREMENTS.md](REQUIREMENTS.md).

---

## Citation

If you use GWV in published research, please cite:

> Johnson, G. A. (2026). *Geophysical Waveform Viewer (GWV): An analyst workstation for
> geophysical waveform data* (Version 1.1.0) [Computer software].
> https://github.com/grejohnson/GeophysicalWaveformViewer

```bibtex
@software{johnson2026gwv,
  title   = {{Geophysical Waveform Viewer (GWV)}: An analyst workstation for geophysical waveform data},
  author  = {Johnson, Gregory A.},
  year    = {2026},
  version = {1.1.0},
  url     = {https://github.com/grejohnson/GeophysicalWaveformViewer},
  license = {BSD-3-Clause},
}
```

---

## Dependencies and Acknowledgements

GWV builds on the following open-source projects:

- [ObsPy](https://www.obspy.org/) — Beyreuther et al. (2010), SSA
- [PyQtGraph](https://www.pyqtgraph.org/) — high-performance scientific graphics
- [PySide6](https://doc.qt.io/qtforpython-6/) — Qt for Python (LGPL)
- [pyasdf](https://seismicdata.github.io/pyasdf/) — Krischer et al. (2016), Seismol. Res. Lett.
- [Natural Earth](https://www.naturalearthdata.com/) — 110m / 50m / 10m land, boundaries, roads,
  and populated places (public domain)
- FOCMEC conventions (Snoke 2003) and FPFIT weighting (Reasenberg & Oppenheimer 1985) for
  first-motion mechanisms; CRUST1.0 (Laske et al. 2013) and LITHO1.0 (Pasyanos et al. 2014)
  velocity profiles; Flinn-Engdahl regionalization via ObsPy

Bulletin data sourced from the International Seismological Centre:

> International Seismological Centre (2023). On-line Bulletin.
> https://doi.org/10.31905/D808B830

CSS 3.0 schema conventions derived from the NNSA Knowledge Base Core (KB Core) schema,
as implemented in the Pisces library (MacCarthy and Rowe, 2014).

---

## License

Copyright (c) 2026, Gregory A. Johnson.

GWV is released under the **BSD 3-Clause License** ([LICENSE](LICENSE)). Third-party library
licenses are listed in [LICENSING.md](LICENSING.md).

Bug reports, ideas and questions are welcome as GitHub Issues — see
[CONTRIBUTING.md](CONTRIBUTING.md).

Contact: geowaveformviewer@gmail.com
