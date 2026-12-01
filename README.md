# Project+ Lossless Adapter Lag Test

Display and emulator latency testing suite for **Project+ 3.2.1** (Brawl Online Dolphin and regular Project+ Dolphin), designed to interoperate with the stock photodiode lag tester built into Input Integrity's **Lossless Adapter**.

Input Integrity's Lossless Adapter Manager 2 ships with a Slippi lag test for Melee. This repository provides an open-source Project+ counterpart using the adapter's existing stock lag-test firmware mode with **no custom firmware and zero flash writes**.

## How It Works

1. **Zero-SD-Copy Project+ 3.2.1 Payload (`src/pplus_lag_test/ppc/lag_test_payload.s`):**
   - Installed via conditional Dolphin `[OnFrame]` patches in an isolated temporary User directory (`RSBE01.ini`, `00000000.ini`, and `ID-<launcher_stem>.ini`), pointing read-only at your existing `sd.raw`.
   - Automatically boots straight from power-on into a live **2-player Human Versus match** (`sqVsMelee` -> `scMelee`) on Final Destination (P1 Mario on GC Port 1 vs P2 Fox on GC Port 2, **99 stocks, infinite time, no items, pause disabled**) in ~6.7 seconds with zero manual menu input - matching Lossless Adapter's Melee 2-player 99-stock infinite-time ruleset with zero CPU AI interference.
   - Suppresses in-match pause (`0x80110310` plus `pauseSwitch = 0`) so the Lossless Adapter's blind Melee setup macro cannot open a menu or exit the match.
   - Emits a 2-second boot-ready rumble handshake (`PADControlMotor` on Ports 1 to 4) once the match starts so the adapter's stock `Slippi lag test` firmware completes setup.
   - Reads P1 and P2 game pads (`gfPadSystem::getGamePadStatus`) right before `GXCopyDisp` and draws an edge-to-edge pure white (`#FFFFFF` on `X`) or pure black (`#000000` on `A`) GX quad over the rendered frame. Verified live in D3D Dolphin to flip on the exact same game frame (0-frame delta) as both Mario (P1) and Fox (P2) entering JumpSquat (`0x0A`).
2. **RAM-Only Lossless Adapter USB Client (`src/pplus_lag_test/usb_protocol.py`):**
   - Speaks only volatile RAM-only control transfers for the adapter's stock `LAG_TEST_AUTO_MELEE` mode (`VID 0x057E`, `PID 0x0337`, whitelisted `bRequest` IDs `{27, 28, 29, 30, 31, 32, 42, 100, 101, 200, 201}`).
   - Structurally omits all bootloader, firmware update, and flash-write commands. Switch your adapter into Slippi Lag Test mode first using the adapter button or Lossless Adapter Manager 2.
3. **Brawl Online & Project+ Setup Auditor (`src/pplus_lag_test/config_audit.py`):**
   - Auto-detects Brawl Online (`%APPDATA%/Brawl Online`) or audits any custom Project+ Dolphin User folder.
   - Checks `VSync`, `ImmediateXFBEnable`, `EarlyXFBOutput`, `RushFramePresentation`, `SmoothEarlyPresentation`, `RollbackPresentPacing`, exclusive fullscreen vs borderless/windowed, graphics and audio backends, `[Online] InputDelay` profiles, and Windows display refresh rates vs max supported refresh rate.
4. **Latency Analysis, Nits Calibration & HTML Report (`src/pplus_lag_test/analysis.py`):**
   - Computes median-window outlier filtering (`<= 30 ms`), quantiles (`0.1%` through `99.9%`), 10% / 60% / 80% / 90% threshold averages, display `0% -> 80%` pixel response time, calibrated luminance waveforms in nits (supporting both rev 3.2+ rising ADC and older inverted ADC adapter boards), attributable vs unattributed system latency breakdown, physical sanity diagnostics, and inline SVG reports.
   - Models Brawl Online's gameplay-rollback (`Gprb::Session`) delay pipeline honestly: Brawl Online runs 0 frames of added delay offline; online matches add GekkoNet local delay (`1f` below ~73 ms ping, `2f` at ~74 to 123 ms ping on Normal Auto), enable GC host-decoded inputs (saving up to 1 frame relative to Brawl's offline async pad queue), and optionally hold presentation by `0 to 8 ms` when `RollbackPresentPacing = True`.
5. **Local Desktop GUI (`src/pplus_lag_test/gui.py`, `launch_gui.pyw`):**
   - Zero-CDN local web workbench bound strictly to `127.0.0.1` with per-session CSRF token protection, launched in a standalone Edge/Chrome `--app` window (or default browser).
   - Never polls USB automatically on startup; provides on-demand RAM-only adapter checking, Brawl Online auto-detection + live Setup Audit, Mock Preview and live hardware runs, saved run history with side-by-side A/B comparison deltas, interactive Canvas luminance (Nits / ADC) and histogram charts, JSON / LAM2 v5 capture import, and standalone HTML export.

## Quick Start

Requires Python 3.10+. The Desktop GUI, auditing, analysis, INI generation, and `--mock` dry-runs use only the Python standard library. Live USB capture requires `pyusb` and `libusb-package` (or a system `libusb-1.0` library).

### Desktop GUI (Recommended)

- **Windows double-click:** Double-click [`launch_gui.pyw`](launch_gui.pyw) in the repository root (opens the desktop app window with no console window).
- **From a terminal:**

```sh
# Install CLI and GUI entrypoints in editable mode
pip install -e .

# Launch the Desktop GUI (add .[usb] below for live hardware capture)
pplus-lag-test gui
```

### Command Line

```sh
# 1. Audit your Brawl Online Dolphin config and monitor refresh rates (read-only)
pplus-lag-test audit

# 2. Dry-run the full analysis + HTML report pipeline with synthetic data (no USB access)
pplus-lag-test run --mock

# 3. Analyze an existing JSON capture (pplus-lag-test JSON or LAM2 v5 JSON)
pplus-lag-test analyze path/to/capture.json --html report.html

# 4. Run a live hardware lag test (adapter already in Slippi Lag Test mode)
pip install -e ".[usb]"
pplus-lag-test run

# Optional: skip auto-boot to navigate CSS / SSS manually instead of direct 2P 99-stock Versus
pplus-lag-test run --no-auto-boot
```

Without installing, you can run directly from the repo root by setting `PYTHONPATH=src` (on Windows PowerShell: `$env:PYTHONPATH="src"; python -m pplus_lag_test gui`).

To target regular Project+ Dolphin instead of Brawl Online, select **Regular P+ Dolphin** in the GUI or pass `--kind project_plus` along with `--dolphin`, `--launcher-dol`, `--user-dir`, `--brawl-iso`, and `--sd-raw`.

## Verification Status

- **Verified in isolated headless Brawl Online Dolphin 0.2.16 (D3D backend, virtual GC controller, read-only `sd.raw`):**
  - Automatic power-on boot straight into 2-player Human Versus (`sqVsMelee` -> `scMelee`, P1 Mario on GC Port 1 vs P2 Fox on GC Port 2, 99 stocks, infinite time, no items, Final Destination, ~6.7 seconds).
  - Boot-ready rumble handshake delivered over Dolphin's SI bus (`rumble_status` verified `on=True, starts=1` on all 4 ports for 120 frames, then `on=False` at frame 121).
  - Pause suppression against `Start`, `Start+B`, and `L+R+A+Start` on both P1 and P2.
  - Edge-to-edge pure white (`mean_luma = 255.00`) and pure black (`mean_luma = 0.00`) output on both Port 1 and Port 2.
  - Exact 0-frame parity between both Mario (P1) and Fox (P2) entering `JumpSquat` (`0x0A`) and the `X` black-to-white quad flip.
- **Verified on host (`make check-host`):** 38 unit tests covering devkitPPC payload re-assembly match, GameSettings INI merging, Brawl Online delay profiles and launcher auto-detection, setup auditor checks, 48-byte USB struct codecs, RAM-only request and direction allowlist enforcement, FIFO USB capture order, ring-buffer log parsing, latency math, calibrated nits conversion, physical diagnostics, duplicate-INI read-only safety, HTML/SVG generation, and headless local GUI server / security / lifecycle watchdog checks.
- **Pending live hardware pass:** End-to-end USB photodiode run with a physical Lossless Adapter connected to Dolphin (RAM-only `bRequest` transfer test + real CRT baseline calibration on Wii hardware).

## Development & Testing

See [docs/testing.md](docs/testing.md) for setting up `local.mk`, running host unit tests (`make check-host`), and running the live D3D payload verification (`make verify-payload`).

## Credits & License

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
See [CREDITS.md](CREDITS.md) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream projects and attributions.
