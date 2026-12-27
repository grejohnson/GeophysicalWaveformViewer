# Installation

GWV requires Python 3.10 or later. Conda is the recommended installation method because it handles binary dependencies (Qt, HDF5) automatically.

---

## Option A: Conda (recommended)

### 1. Install Miniforge

If you don't have conda, install [Miniforge](https://github.com/conda-forge/miniforge#download):

- **macOS:** `brew install miniforge` or download the installer from the link above
- **Linux:** `wget` the installer and run `bash Miniforge3-Linux-x86_64.sh`
- **Windows:** download and run the `.exe` installer

### 2. Create the environment

```bash
cd GWV
conda env create -f environment.yml
conda activate gwv
```

### 3. Run

```bash
python -m gwv
```

---

## Option B: pip + virtual environment

### 1. Create a virtual environment

**macOS / Linux:**

```bash
python3 -m venv venv
source venv/bin/activate
```

**Windows (PowerShell):**

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```bash
pip install PySide6 pyqtgraph obspy numpy scipy sqlalchemy matplotlib pyasdf
```

### 3. Run

```bash
cd GWV
python -m gwv
```

---

## Optional: shell alias

To run GWV from any directory without activating the environment first:

```bash
# Add to ~/.zshrc or ~/.bashrc
alias gwv="cd ~/path/to/GWV && conda run -n gwv python -m gwv"
```

Or if you always activate the environment manually:

```bash
alias gwv="cd ~/path/to/GWV && python -m gwv"
```

---

## Platform Notes

### macOS

- On Apple Silicon (M1/M2/M3/M4), all dependencies have native ARM wheels. No Rosetta needed.
- If you see a font warning about "Courier" or "Sans Serif", it is cosmetic and does not affect functionality.

### Linux

- PySide6 requires a working display server (X11 or Wayland).
- Some distributions may need system packages for Qt:
  ```bash
  sudo apt install libgl1 libegl1   # Debian/Ubuntu (Ubuntu ≤ 22.04: libgl1-mesa-glx)
  ```
- **Ubuntu (Wayland):** Install `libxcb-cursor0` to fix invisible mouse cursor:
  ```bash
  sudo apt install libxcb-cursor0
  ```
  GWV automatically falls back to XCB (XWayland) on Wayland sessions to avoid orphaned windows and broken resize handles.

### Windows

- Use Python from [python.org](https://www.python.org/downloads/) or the Microsoft Store. The conda path is generally smoother on Windows.
- Ensure your Python is 64-bit:
  ```bash
  python -c "import struct; print(struct.calcsize('P') * 8)"  # should print 64
  ```

---

## Verify the Installation

```bash
python -c "import gwv; print('GWV import OK')"
```

To launch with debug output:

```bash
GWV_DEBUG=5 python -m gwv
```

Debug levels: 1–2 (errors/warnings), 3–4 (lifecycle events), 5–6 (per-operation detail), 7–10 (hot-path spam).

---

## Data download limits (EarthScope)

Since 15 December 2026 EarthScope limits waveform downloads made **without an account** to
**1 GB per day per IP address** — shared by everyone on the same network (campus, lab, VPN).
Over the limit, downloads are refused (HTTP 429) until the top of the next hour or midnight
UTC; GWV tells you when this happens.  Signed-in users get 1 TB per day, but GWV cannot sign
in to EarthScope yet (ObsPy 1.5 has no EarthScope token support).  Station metadata, event
searches and other data centers (e.g. EIDA) are not affected.  Details:
https://groups.google.com/a/earthscope.org/g/data-announcements/c/hkhVVHAnefU
