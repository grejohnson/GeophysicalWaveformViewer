# Geophysical Waveform Viewer (GWV) — Architecture Requirements & Guardrails
*Last updated: December 2026*

---

## 1. What Is Working — Do Not Break

### Core Architecture

- **`state.py`** is the single source of truth for all runtime-mutable data. Every module reads
  and writes through it. Do not introduce module-level data state outside of it.

- **`actions.py`** — all domain state mutations (event origin, filter band) go through
  `set_event()`, `set_filter()`, `clear_event()`. These mutate `state.py` and emit the
  matching bus signal. Callers that sequence their own refresh (event-bar switching, project
  restore, AutoPick's per-origin loop, clear data) use `set_event_quiet()` — partial update,
  no signal. `event_time` is always stored as an epoch float. Do not patch
  `state["event_*"]`, `state["orid"]` or `state["freqmin"/"freqmax"]` directly elsewhere.

- **`signals.py`** Qt signal bus (`status`, `refresh`, `loaded`, `inv_loaded`, `fk_done`,
  `psd_done`, `arrivals_changed`, `origin_changed`, `wfdisc_changed`, `traces_changed`,
  `selection_changed`, `location_done`, `predicts_done`, `filter_changed`) — all cross-module
  events go through this bus.

- **`app.py`** wires all signal connections once at startup in `main()`. No other module calls
  `.connect()` on signals except via `connect_until_closed()` in `signals.py` (dialogs).

- **`theme.py`** — all colors are tokenized here. No hex literals anywhere else in the codebase.
  Toggle via `theme.set_theme()`; persistence via `~/.config/gwv/settings.json`. All dialogs
  re-style on `theme.bus.changed`. `hover()` and `pressed()` return solid pre-blended colors —
  no alpha compositing in QSS.

### Signal Processing Pipeline

- **`dsp.py`** — `process_trace`, `_mk_cache_key`, `_compute_response`, `_compute_fk`,
  `_compute_psd_data`. These are pure functions; they read from `state` but never mutate it
  directly.

- **`plot/canvas.py`** — `ensure_cached` (background worker, cache management),
  `refresh_traces`, `redraw`. The worker snapshots all state it needs at spawn time. The cache
  key is per-slot (`_mk_cache_key(sid)`), not global.

- **Per-slot filter overrides** — `state._slot_filter` (dict: sid → (fmin, fmax)) holds
  per-trace filter settings. "No Filter" on a selected trace stores explicit `(0.0, 0.0)` —
  do not pop the override, which would silently revert to the global filter.

- **Per-station response removal** — `state["resp_stas"]` (set) is the gate.
  `state["remove_response"]` is derived (`bool(resp_stas)`). `_resp_peaks` is for the
  info ruler display only. `_raw_trace_data` ensures deconvolution always starts from raw counts.

- **Zoom handler wiring** — `sigXRangeChanged` and `sigYRangeChanged` are connected at app
  startup in `app.py`, not inside `build_figure()`. This prevents dead zoom handlers after
  project restore. `build_figure()` disconnect/reconnect pair stays balanced so there is never
  a double connection.

- **Cursor re-add after `pw.clear()`** — `build_figure()` re-adds all live cursor overlays
  (dual cursor, ref line, crosshair) immediately after `pw.clear()`. Do not remove this — it
  prevents the dual cursor from silently dying on every filter change.

### Project Lifecycle

- **`analysis/project.py`** — `new_project`, `open_project`, `save_project`, `close_project`,
  `sync_session_from_state`, `restore_session_to_state`. All project state flows through
  `SessionState` dataclass → `project.json`.

- **`trace_provenance.json`** — per-slot sidecar written by `_write_provenance` on every
  project save. Records source file, filter state, response removal, display scale, station
  coordinates, and CRC32 data checksum. Read by `apply_provenance` on restore for exact
  pick-to-lane matching.

- **`analysis/db.py`** — `GWVDatabase` wraps all CSS 3.0 tables. All DB access goes through
  `GWVDatabase` methods — no raw SQLAlchemy queries elsewhere.

- **`restore_session_to_state`** reads `db.get_preferred_origin()` as authoritative; session
  JSON is fallback. Per-slot filter overrides are restored for any slot whose filter differs
  from the global — including LP-only `(0, fmax)` and explicit no-filter `(0, 0)`.

- **FDSN per-trace SAC files** — each downloaded trace is written to its own `.sac` file,
  named by NET_STA_LOC_CHAN **and the segment start time** (a server returns one channel in
  several segments — EarthScope splits at 00:00 UTC; under one name they overwrote each other
  and 18 h of a 24 h download vanished). `tr._file_path` is stamped on the trace object at
  download time and used by `_write_project_wfdisc` to map wfdisc rows to source files.
- **Segment stitching (`dsp.stitch_segments`, FDSN download)** — consecutive segments of a
  channel are joined only when on the same sample grid and either overlapping with
  IDENTICAL samples (duplicate dropped) or ≤ `STITCH_MAX_GAP` (3) samples apart (linear
  fill). Larger gaps and overlaps whose samples differ stay separate and are logged —
  conflicts are never resolved silently.

### Dialogs — Complete and Wired

- **`dialogs/amplitude_dialog.py`** — 9 calibrated amplitude methods: A5/2 half peak-to-peak
  (nm, mb/IDC), Lg 3rd-largest swing (nm, mb(Lg)/Nuttli), broadband velocity peak (nm/s,
  mB/IASPEI), Wood-Anderson peak (nm, ML), peak ground velocity (nm/s), peak-to-peak velocity
  (nm/s), peak displacement (nm), pressure peak (Pa), RMS pressure (Pa). Each method performs
  its own deconvolution with a per-method prefilter; filter-gain correction applied at band edge.

- **`dialogs/autoamp.py`** — batch automatic amplitude measurement over associated picks;
  method-selection dialog; SNR gating.

- **`dialogs/autopick.py`** — multi-band STA/LTA automatic picker (6 bands 0.5–9 Hz,
  MAD-adaptive thresholds, Maeda AIC onset refinement); auth='AutoPick'; analyst picks
  (auth='GWV') never modified; scoped runs; picks land on a new same-hypocenter origin.
  **First P** / **First S** pseudo-phases (`FIRST_P`, `FIRST_S`, `_resolve_first`) — see
  the AutoPick rules below.

- **`dialogs/magnitude_dialog.py`** — network magnitude: Veith-Clawson (1972) mb and
  Gutenberg-Richter (1956) mB with MLE network mean (Ringdal 1976), Student-t confidence/
  prediction bands, distance gating, outlier flagging, amp-Q distance residual plot.
  Writes CSS `netmag`/`stamag`.

- **`dialogs/bulletin_compare.py`** — side-by-side origin comparison across imported bulletins.


- **`dialogs/correlate_dialog.py`** — normalized cross-correlation in the dual-cursor window;
  Reference and Matrix modes; Align on Pick. A measurement tool, not a detector.

- **`dialogs/export_dialog.py`** + **`analysis/css_export.py`** — Data ▸ Export CSS Tables…;
  fixed-width CSS 3.0 / KB Core flat files (`<basename>.origin`, `.arrival`, `.detection`, …)
  with per-table selection; SeaTools-readable.

- **`dialogs/fetch_coords_dialog.py`** — FDSN Federator coordinate lookup for loaded traces
  with no coordinates; per-row approval; writes proper CSS site + sitechan rows.

- **`analysis/triad.py`** — pick-time array back-azimuth (hydro triads, mini-arrays);
  writes CSS `azimuth`/`delaz`/`slow`/`delslo` on the arrival.

- **`dialogs/array_analysis_dialog.py`** — infrasound array diagnostics: CSDM eigenvalue
  ratios vs frequency, Neidell-Taner semblance vs time, trace velocity vs frequency scatter,
  azimuthal power rose diagram.

- **`dialogs/bulletin_dialog.py`** — ISC/FDSN/USGS ComCat bulletin import (plus NEIC CSV
  import and per-event NEIC phase-data fetch). Three-phase flow:
  (1) metadata query for ALL pick stations via `get_stations(level='channel')` — no waveform
  cap; (2) per-event channel availability dialog with filter bar (Types/Net/Sta/Chan/Phase/
  Dist/Picks≥N) and smart defaults (instrument-H preferred, highest sample rate, fast bands
  only); (3) targeted bulk waveform download reporting empty channels.

- **`dialogs/fdsn_dialog.py`** — bulk FDSN download, append mode, per-trace SAC write,
  pre-emit inventory merge on worker thread. Non-modal (one instance). Stations: All /
  Loaded / Unloaded (matched by NET.STA). Pre/post window ≤ 86 400 s each side (shown in
  seconds in the channel-selection window too). Writes each channel's azimuth/dip
  (`cmpaz`/`cmpinc`) from the inventory; stitches server-split segments. An empty or mostly
  empty result from a non-EIDA center suggests EIDA (station lists are shared between
  centers, European waveforms are not).

- **`datasources/fdsn_client.py`** — `make_fdsn_client()`, the ONE way GWV builds an ObsPy
  FDSN client: service discovery off (ObsPy caches a partial discovery for the whole
  process), longer timeouts for slow centers (Raspberry Shake).

- **`analysis/pol3c.py`** + **`dialogs/pol3c_ring_dialog.py`** — 3C Polarization Ring:
  per-station horizontal PCA + Σ Z·R hemisphere rule, Wiechert free-surface slowness,
  Bartlett slowness map (FK convention), ring fit of residual vs azimuth (orientation bias
  *c* + origin shift, flips and outliers). SNR = 3C signal rms / rms of the 5 s pre-pick
  noise, same band. First P phase choice; per-station parameters; Az def table shared with
  Locate; optional band/window search.

- **`dialogs/fk_dialog.py`** — FK beamforming (Bartlett); 1σ/95%
  confidence ellipses from TDOA covariance; Accept FK stores beam direction to DB.

- **`dialogs/fk_trend_dialog.py`** — sliding-window FK trend via ObsPy `array_processing`.

- **`dialogs/location_dialog.py`** — Geiger iterative least-squares event location (L1/L2,
  Tikhonov regularization); error ellipse preview on map; pick table is read-only.

- **`dialogs/map_dialog.py`** — equirectangular world map; station/event markers; measurement
  tool (great-circle distance + azimuth, geodetically correct); 1σ/95% error ellipse overlay.

- **`dialogs/metadata_dialog.py`** — four tab groups:
  - 📡 Sensor Metadata: site, sitechan, sensor, instrument (inline editing, cascade delete)
  - 🌍 Data & Analysis: wfdisc, arrival, assoc, origin, origerr, event, netmag, stamag,
    amplitude (dry-run cascade preview for wfdisc/arrival/assoc/origin/origerr)
  - 🔗 Trace Provenance: read-only per-slot file/filter/resp/scale/CRC32
  - 🏐 Source Mechanism: focal mechanisms from bulletin imports, beachball rendering
  Editing an origin row immediately synchronizes canvas/map/predictions via `origin_changed`.

- **`dialogs/polarization_dialog.py`** — 3-component covariance eigendecomposition (Flinn
  1965, Jurkevics 1988). Ref-time window: pick or TauP-predicted arrival time with
  user-adjustable before/after offsets (default −2.0/+13.0 s). Gold band marks the ref window
  on all attribute panels. 180° ambiguity resolved by upward Z-component polarity enforcement.
  Human-readable UTC time fields (not epoch seconds).

- **`dialogs/predictions_dialog.py`** — TauP model selector (iasp91/ak135/prem); infrasound
  celerity mode (Kulichkov windows vs IDC-style range bins); per-phase checkboxes; availability
  gated by loaded channel types.

- **`dialogs/psd_dialog.py`** — Welch PSD with Peterson NLNM/NHNM (seismic) and Bowman/
  Marty (infrasound) noise model overlays. Multiple windows may be open simultaneously.

- **`dialogs/response_dialog.py`** — per-station instrument response removal/restore. Only
  the station selected in the dropdown is affected. Restarts from `_raw_trace_data`. Every
  StationXML arrival (FDSN fetch via `app._on_inv_loaded`, or Load file) runs
  `db.fill_sitechan_from_inventory`: hang / vang / edepth into the sitechan row each loaded
  trace resolves to (session working copy — persisted on Save Project).

- **`dialogs/project_dialog.py`**, **`dialogs/pick_table_dialog.py`**,
  **`dialogs/event_dialog.py`**, **`dialogs/load_summary_dialog.py`**,
  **`dialogs/shortcuts_dialog.py`** — complete and wired.

- **`plot/spectrogram.py`** — STFT panel with debounced region cursor, wired to View menu.

- **`plot/info_ruler.py`** — left-panel station info (NET.STA left-aligned / channel /
  dist+baz) + amplitude scale bars; per-lane filter label reads per-slot override, not global;
  row heights locked to ViewBox data-range for perfect lane alignment.

### Picks

- **`picks.py`** — DB-backed pick state (`_db_picks`); Ctrl+Z undo (10 deep); click to place,
  drag to move (persisted via `db.update_arrival_time`), right-click to delete. Auto-associate toggle (`A` key) links picks to active orid.
  Lane matching is channel-aware: picks land on their exact sta/chan lane; `chan='-'` bulletin
  picks default to the Z channel. Both seismic and infrasound phases offered on every channel
  (cross-phenomenology; locator dispatches by phase name, not channel).
  Pick markers reposition immediately on lane delete/insert via `_refresh_picks()` after
  `redraw()`. **A pick made while ORID N is active belongs to ORID N** — the lane-owner
  guess (`_lane_owner_orid`) is used only when no origin is active; the right-click
  shortcuts (Associate / Unassociate / **Time defining for ORID:N** → `db.set_timedef`)
  target the active origin.

### Predictions

- **`predictions.py`** — TauP + celerity predicted arrival engine. Ground-coupled airwave
  (`"I"` at 0.33 km/s) is plotted on seismic channels. Locator dispatches by phase name only
  — channel type is never consulted in location math. TauP's generic `P` / `S` are dropped
  where they duplicate Pg/Pn/Pb (Sn) — within `SAME_ARRIVAL_SEP` (0.5 s P, 0.9 s S);
  time-based, so any velocity model works. Only predictions follow this: the locator asks
  TauP by each pick's own name, so stored `P` picks locate exactly as before.

### Data Loading

- **`trace_io.py`** — DataSource registry, companion CSS flat-file import
  (`_import_companion_css`), synthetic wfdisc rows from trace stats, append mode merge
  (deduplicates by `(station, channel, starttime)`), `_loaded_source_files` extended not
  replaced in append mode.

- **`datasources/`** — SAC, MiniSEED, ASDF/HDF5, wfdisc handlers registered by extension.
  GeoCSV present but not formally validated.

- **`analysis/metadata.py`** — CSS flat-file parsers: token-based for `site` and `sitechan`
  (handles any column-width variant); whitespace-split for `arrival`, `origin`, `sensor`;
  wfdisc uses column-position parser with instype-position auto-detection.

### CSS / DB Integrity

- **`import_arrivals`** — dual duplicate guard: skip if `arid` already exists AND skip if
  `(sta, time)` natural key already exists. Prevents duplicate arrivals from multiple import paths.

- **`import_wfdisc_rows`** — wfid collision from different files: if same wfid exists but
  different `(sta, chan, time)`, assigns a new wfid rather than overwriting.

- **`_fix_assoc_schema`** — removes the non-standard `UNIQUE(arid)` constraint on the assoc
  table at DB open (confirmed bug; see MacCarthy and Rowe 2014 / Pisces issue #86).

- **`add_origin`** — IntegrityError catch for duplicate origins; rounds fields to CSS precision.

### Widgets

- **`widgets/event_bar.py`** — horizontal multi-origin selector bar; hidden when ≤1 origin;
  "Load Origin" sorts by distance and zooms to event time window.

- **`widgets/axis.py`** — `_WheelViewBox`: scroll-to-scroll traces, Ctrl+scroll for per-lane
  amplitude, middle-drag box zoom, middle-click undo zoom, right-click undo in rect mode,
  Ctrl+drag rubber-band multi-lane selection.

### Debug

- `python -m gwv --debug` / `GWV_DEBUG=1` through `GWV_DEBUG=10`.
  All `[PT]`, `[EC]`, `[FL]`, `[INV]`, `[FDSN]`, `[DB]` prints are permanent, gated by
  `DEBUG_LEVEL`. Do not remove them.

---

## 2. What Needs Work (Active / Outstanding)

- **Missing channel warning** — picks outside the loaded data window are silently not rendered.
  A status-bar note ("N picks outside loaded data window") would improve visibility.

- **Auto-fetch missing channels** — after `load_db_picks`, offer to retrieve waveforms for
  pick stations with no loaded data, reusing the bulletin availability dialog infrastructure.

- **GeoCSV validation** — GeoCSV datasource is present but untested. Do not claim format
  support in documentation until validated.

- **`environment.yml` lockfile** — run `conda env export --no-builds > environment.yml`
  before publication to lock exact dependency versions.

- **Dockerfile** — not yet created.

---

## 3. Architectural Guardrails

### State

- **All runtime state lives in `state.py`.** If a module needs to remember something across
  calls, it goes in `state.state` (dict) or one of the typed containers (`_inventory`,
  `_resp_peaks`, `_raw_trace_data`, `_slot_filter`, etc.). Never store it as a module-level
  variable in a dialog or processing module.
- **No module owns data.** A dialog reads `state["unique_traces"]`; it does not hold its own
  trace list.
- **`_st._project[0]` is the live project handle.** Set on open, `None` on close.
  DB access goes through `_st._db[0]`, set and cleared alongside `_st._project[0]`.

### Signals

- **Cross-module events go through `signals.py`.** A dialog that changes domain data emits a
  signal; it does not call another module's function directly.
- **`connect_until_closed(dlg, signal, slot)`** must be used for all dialog-to-bus connections.
  Not doing so accumulates stale slots every time the dialog is reopened.
- **Background threads never mutate state directly.** Workers snapshot what they need at spawn
  time; return results via signals. The GUI thread applies results.

### Theme

- **No hex literals outside `theme.py`.** All colors go through `theme.get()`, `theme.rgba()`,
  or `theme.qcolor()`.
- **Stylesheets are functions, not constants.** Every stylesheet string must be built inside a
  function and re-invoked on `theme.bus.changed` so dialogs re-style on toggle.
- **`hover()` and `pressed()` return solid colors.** Qt alpha compositing in stylesheets is
  unreliable across platforms. Never use `{color}cc` alpha-suffix tricks.

### Processing

- **`dsp.py` functions are pure.** They read from `state` but do not mutate it. Side effects
  (cache writes, `_resp_peaks`) happen in the calling layer (`canvas.py`).
- **Cache keys are per-slot.** `_mk_cache_key(sid)` includes the slot's individual filter
  override and response state. Never use a global cache key.
- **Worker `resp_stas_snap` must exactly match `_mk_cache_key` logic.** Mismatch = infinite
  spawn loop.

### Project / DB

- **All DB access goes through `GWVDatabase` methods.** No raw SQLAlchemy queries outside
  `analysis/db.py`. The one exception is the SQLite *file* layer in `analysis/workcopy.py`
  (sqlite3 backup API to copy/commit the working copy); its Save-summary diff reads both
  files through `GWVDatabase(..., init=False)` (read-only: no schema creation, no writes).
- **SQL stays dialect-neutral.** No SQLite-only statements (`INSERT OR IGNORE`,
  `sqlite_master`, …) on the general path; anything SQLite-specific is gated on
  `engine.dialect.name == 'sqlite'`.
- **IDs come from `_next_id()`** — `max(lastid counter, MAX(id)) + 1`, advancing the counter
  (keynames `table.col`, e.g. `arrival.arid`). IDs are never reused, even after the newest row
  is deleted. Bulk imports raise the counter with `_bump_lastid()`.
- **One CSS dataset per import.** A dataset is one folder + one filename prefix (`A.origin`,
  `A.assoc`, `A.wfdisc` …; `metadata.css_dataset_key`). Every path that imports CSS files —
  manual Import Metadata selections and the wfdisc companion scan on load — goes through
  `metadata.import_css_datasets()`, which calls `import_css_tables()` once per dataset. Never
  concatenate two datasets' rows into one call: the id maps are keyed by the file's ids, so
  two datasets numbered from 1 would be cross-linked. Within one dataset, a file id used by two
  different rows is dropped from the map and reported (its references are not attached).
  Files without a `<prefix>.<table>` name are each their own dataset (documented in README).
  Loading a wfdisc imports the event tables of THAT dataset only; other datasets in the folder
  contribute station tables only.
- **Never copy a primary key from a file onto an existing row.** All CSS flat-file imports
  (and wfdisc rows) go through ONE routine, `GWVDatabase.import_css_tables()`, in ONE
  transaction per dataset: instrument → sitechan → site → sensor → wfdisc, then origin → event →
  arrival → assoc / origerr → netmag / amplitude → stamag. New rows get new ids from
  `_next_id()`; the file's inid / chanid / orid / evid / arid / magid / ampid are remapped
  old → new for the rows of the same import; a re-import matches on natural keys (arrival:
  sta + chan + time + iphase; origin: time + lat + lon + depth + auth; assoc: mapped arid +
  orid; netmag: mapped orid + magtype + auth; amplitude: mapped arid + amptype + time; stamag:
  mapped magid + sta + arid). An event that existed before the import is never rewritten.
  A reference to an event-side id not in the import is never attached by number — the row is
  skipped and reported. A chanid not in the import is looked up in the project (sta + CSS
  chan + epoch) — several candidates or none → -1, reported in the load summary. A failed
  import rolls back entirely and is shown in the load summary / an error dialog.
  Instruments are the same row only if name, type, resolved response file and calibration
  all match (`_find_instrument`) — the name alone never merges two stations.
- **Cascades follow chanid.** A wfdisc / arrival / sensor row belongs to the channel being
  deleted if its chanid points at one of that channel's sitechan rows (`GWVDatabase._owned`);
  only a row with no valid link falls back to name matching (packed variants included). A row
  linked to a different sitechan row is never deleted because its name matches. The
  "sensor already exists" check in populate also follows chanid (no duplicate sensor under a
  second name). Orientation lookups (Polarization, First-motion) use StationXML first, then the
  sitechan row the trace's waveform is linked to (`get_sitechan_for_trace`), then names.
- **Azimuth-defining is ONE flag: `assoc.azdef`** for the (arrival, origin) pair — `'d'` = the
  back-azimuth defines that origin's location, `'n'` = measured but excluded, `'-'` = never
  decided → excluded. The Locate dialog (its "Az def" column; it passes an azimuth to the
  locator only for `'d'`) and the 3C Polarization Ring (its table) both read and write it
  through `db.get_azdef_flags` / `db.set_azdef`, so they always agree. The measurement itself
  is `arrival.azimuth` / `delaz`; `azres` is written with each location. No global
  "use azimuth" switch.
- **`timedef = 'n'` keeps a time out of the location.** An association made only for an
  azimuth (ticking Az def on an unassociated pick, or the ring's AutoPick of unpicked
  stations) carries `timedef 'n'`; Locate starts those arrivals unchecked. An unreviewed
  AutoPick time never moves an origin by default.
- **Locate uses azimuth-only picks.** A row with **Az def** ticked and its time unticked is
  sent to the locator azimuth-only (`time_defining: False`): its azimuth row is used, its
  time row is not. At least one time pick is still required (origin time); RMS, `ndef` and
  `sdobs` count time picks only, `nass` counts all. Its time residual is shown in
  parentheses. Accept writes its association with `timedef 'n'`, `azdef 'd'` and `azres`,
  including after **Update in place**. Time picks and azimuth-only picks are deduplicated
  separately at co-located stations.
- **Azimuth rows are weighted by their own `delaz`** — miss distance ÷ (D × σ_az), scaled to
  the time rows' reference uncertainty, like a time residual ÷ its deltim; **Az weight**
  multiplies that (1 = statistical). An azimuth without `delaz` keeps the old fixed weight
  (1 km off the bearing ≈ 1 s of time). 0.0° is a bearing, never "missing" (also in the
  FK seed).
- **Stored azimuths say where they came from** (`arrival.commid` → `remark`). Each tool
  writes ONE tagged remark line (≤ 80 characters, value first — the 3C ring's tag is `3C:`,
  e.g. `3C: BAZ180.3+-5.1 P …`); `db.set_arrival_remark(arid, text, tag)` replaces only
  lines starting with that tag and keeps every other line (an analyst's note on the pick),
  renumbered. A stored azimuth is a tool's own only if its tagged line's value equals
  `arrival.azimuth` (±0.05°); otherwise — another tool (FK), a hand edit, an import —
  replacing it asks first and names `arrival.auth` as the source. 0.0° is a value, not
  "missing". A flipped station (|residual| > 90°, whatever its flag) asks raw vs +180°.
  `delaz` includes the model error (√(σ² + σ_model²)), never the window statistic alone.
  Orphan remark rows are purged when a database is opened (never mid-session — Ctrl+Z).
- **chanid links are real.** Every wfdisc / arrival / sensor row points at its sitechan row
  (`_resolve_chanid`, one rule). `fill_chanids()` re-links on Save, after a metadata import,
  after a sitechan edit, and before CSS export; -1 only when there is no metadata or the
  match is ambiguous.
- **Loc-packed chans belong to their base channel.** A wfdisc/arrival chan such as `BHZ00`
  or `BHZ_10` is the `BHZ` channel for cascade deletes unless it has its own sitechan row.
- **`save_project` is the only place that writes `project.json` / `project.db`** to disk.
  Do not write from dialogs directly.
- **Per-trace SAC files.** Each wfdisc row must point to its own single-trace SAC file.
  Never point multiple wfdisc rows at the same MiniSEED container.
- **Origins are never cascade-deleted.** Deleting arrivals, assocs, or wfdisc rows must
  never pull origins or events into the cascade — even if an origin loses its last assoc.
  Origins/origerr/event rows are deleted only when the analyst deletes them directly.

### Channel codes

- **One pressure-channel rule:** `constants.is_pressure_chan()` — SEED instrument code
  (2nd char) `D`. `F` as instrument code is a magnetometer and must not match.

### AutoPick physical limits (`dialogs/autopick.py`, AutoPick only)

Analyst picks are the analyst's call; these limits apply to AutoPick and to the 3C
Polarization Ring's AutoPick, through the same helpers (`_guard_phase`, `_hard_window`,
`_extend_window`). Edit the numbers in `PHASE_MAX_DEG` and the constants beside it.

- **Distance:** Pg / Pb / Sb ≤ 10°, Sg / Lg ≤ 30°, Pn / Sn ≤ 18° (and only when first),
  Rg ≤ 3° and only from sources ≤ 10 km deep. TauP body waves need no entry — TauP returns
  them only where their rays exist.
- **Depth phases:** pP / sP / pS are not picked when predicted < 3 s after P (S) — a
  shallow source's depth phase is the same onset.
- **Crossover:** Pg and Pn (Lg and Sn) predicted < 2 s apart are one onset — picked once,
  labelled with the phase predicted first (AutoPick may store Pn when only Pg was asked).
  A single-phase 3C ring run treats that as a skip; First P accepts it.
- **First P / First S:** one pick per station. First P = the earliest P-type prediction
  valid at that distance (P / Pn / Pg / Pb). First S = the earliest S-type prediction AFTER
  the first P (the fixed-velocity Lg can land before P near a deep source); inside 10° TauP's
  crustal `S` is the direct S and is stored as **Lg** (Lg ≡ Sg — one wave, two names) with
  TauP's depth-aware time. Each is stored under its real name.
- **One onset, one pick:** a new pick is not stored if the same sensor already has a pick of
  the same wave type under another name within `SAME_ONSET` (old `P` vs new `Pn`) — Locate
  would count the onset twice.
- **Search windows**, selected phases or not: a P-type window ends halfway to the first
  S-type prediction; an S-type window starts halfway from the first P-type prediction;
  Pg behind Pn starts halfway from Pn. A window left shorter than 5 s grows **backward**
  toward 5 s (never past that floor; its end never moves); only if it still can't reach
  5 s is the phase skipped, with the reason.
- **Wave type** is read from the phase name's last leg; infrasound names (I, Iw, Is, It)
  and surface / hydroacoustic phases (Rg, LQ, LR, T) have none.

### CSS Parsing

- **Site and sitechan parsers are token-based.** Fixed-width positions vary between CSS
  generators. Do not revert to fixed-column parsing.
- **Arrival deduplication is dual-key.** Both `arid` match and `(sta, time)` natural key
  must be checked. Removing either check re-introduces the duplicate arrival bug.
- **`import_wfdisc_rows` uses same-natural-key logic for collision.** If wfid exists but
  `(sta, chan, time)` differs → assign new wfid. Overwriting is wrong.

### Dialogs

- **Dialogs do not hold persistent application state.** Widget state is local; anything that
  must survive dialog close goes into `state.py`.
- **Singleton dialogs use `_dlg_ref = [None]`.** Check before creating; raise/show existing.
- **A dialog that can open the map must not be Qt-modal.** An application-modal `exec()`
  (and the windows it opens) freezes the map from "Send to Map". Use `show()`, and block a
  flow with a local `QEventLoop` + `setEnabled(False)` on the parent (bulletin cart pattern).
- **Every FDSN client comes from `datasources/fdsn_client.make_fdsn_client()`.**

### Waveform display

- **Lanes are one unit tall; traces stay inside them** (`canvas.lane_y`): centred on the
  on-screen mean when zoomed (whole-trace mean otherwise), clipped at ±0.48 lane. A lane
  with nothing to draw clears its curve (a stale curve showed in another lane after a
  scroll); an empty processed trace is skipped, never indexed.
- **Delete operations must actually delete from the DB.** Stub deletes that only update the
  UI view are bugs.

### General

- **Do not add features beyond what was asked.** A bug fix does not need surrounding cleanup.
- **Do not remove DEBUG prints.** All `[PT]`, `[EC]`, `[FL]`, `[INV]`, `[FDSN]`, `[DB]`
  prints are permanent documentation of the live call chain, gated by `DEBUG_LEVEL`.
- **Do not mock the DB in tests.** Use a real SQLite in-memory or temp-file DB.
- **`pg.setConfigOption('useOpenGL', True)`** is set in `app.py` before any `pg` widgets are
  created. Alpha overlays (REGION_REF, DELTIM bands) must be visually verified under OpenGL —
  translucent fills can render muddier under GL than raster. Scale back alpha values if bands
  appear muddy.
