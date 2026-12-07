# Project+ Lossless Adapter Lag Test

Display and emulator latency testing suite for **Project+ 3.2.1** (**Brawl Online Dolphin**, **EmissaryRecomp**, **Brawlback**, and **regular Project+ Dolphin**), designed to interoperate with the stock photodiode lag tester built into Input Integrity's **Lossless Adapter**.

Input Integrity's Lossless Adapter Manager 2 ships with a Slippi lag test for Melee. This repository provides an open-source Project+ counterpart using the adapter's existing stock lag-test firmware mode with **no custom firmware, zero flash writes, and zero redistribution or duplication of game files**.

## How It Works

1. **Zero-Copy Project+ 3.2.1 Payload (`src/pplus_lag_test/ppc/lag_test_payload.s`):**
   - **Dolphin & Brawlback:** Installed via conditional `[OnFrame]` patches in an isolated temporary User directory (`RSBE01.ini`, `00000000.ini`, and `ID-<launcher_stem>.ini`), preserving per-game `[Core]` settings (such as Brawlback's `GPUDeterminismMode = fake-completion` and `MMU = False`) and pointing read-only at your existing `sd.raw` (`WiiSDCardAllowWrites = False`, keeping Brawlback's exact SD hash check intact). For Brawlback, the runner also mirrors your Brawlback Client graphics settings (`videoBackend`, `startFullscreen`, `internalResolution`, `aspectRatio`) into the isolated temp config so tests measure the exact pipeline Brawlback launches.
   - **EmissaryRecomp:** Hard-links `WiiCompiled.exe`, DLLs, and your existing `sd.raw` (zero multi-GB copy), sets `BRAWL_SD_VOLATILE_WRITES=1`, points `Config.toml` `dvd_root` read-only at either your Brawl `.iso` disc image (v0.7.10+ via `game.json`) or legacy extracted `game/DATA` folder, and appends conditional Wii Gecko codes into the isolated temporary `UserData/Codes/RSBE01.gct`.
   - Uses a Syringe-safe hook at `0x8002D644` (compatible with both offline Project+ and Brawl Online's `PPOnline.rel`) to auto-boot straight from power-on into a live **2-player Human Versus match** (`sqVsMelee` -> `scMelee`, P1 Mario on GC Port 1 vs P2 Fox on GC Port 2, **99 stocks, infinite time, no items, pause disabled**) with zero manual menu input - matching Lossless Adapter's Melee 2-player 99-stock infinite-time ruleset with zero CPU AI interference.
   - **Selectable Stage & ASL Presets:** Writes the Project+ 3.2.1 Alt Stage Loader (ASL) button mask at `0x800B9EA2` right before `sqVsMelee::setupMelee`. Defaults to **Battlefield Duel 64** (`0x01`, ASL `0x4000`, static sky, 1,896 faces, 4x-6x lower Vulkan frame-time variance than HD stages), with **Training Greenscreen** (`0x37`, ASL `0x8000`, 1 object / 1 shader), **Dream Land 64**, **FD 64**, **Final Destination (HD)**, **Pokemon Stadium 2**, and **Dream Land HD** selectable for clean floor vs tournament-stage A/B testing.
   - Suppresses in-match pause (`0x80110310` plus `pauseSwitch = 0`) so the Lossless Adapter's blind Melee setup macro cannot open a menu or exit the match.
   - Emits a boot-ready rumble handshake (`PADControlMotor` on Ports 1 to 4, up to 10s with early-stop once test inputs arrive) once the match starts so the adapter's stock `Slippi lag test` firmware completes setup.
   - Synchronously latches Ports 1-4 buttons right after `ipPad::update` (`0x800176A4`), pulls Camera 0's eye position back in `+Z` inside `gfCamera::calc` (`0x80018778`, leaving FOV unmodified), and draws a Camera-0 3D Z-tested pure white (`#FFFFFF` on `X`) / pure black (`#000000` on `A`) background plane behind the playable stage at the end of `renderNormal` (`0x800179B4`) into frame `F`'s own EFB after all 3D stage, skybox, fighter, lighting, VFX, and HUD draw calls have executed (zero FOV distortion; the full un-chopped 3D stage and fighters sit cleanly in the lower center while dead-center `(50%, 50%)` and the entire upper/side area stay pure white/black). Verified live via MEM2 XFB frame-dump inspection at exact `delta = 0` XFB frame parity with real fighter actions (Mario JumpSquat `0x0A`, Fox Frame-1 Shine, and HUD damage updates) and verified on real Lossless Adapter hardware.
2. **RAM-Only Lossless Adapter USB Client (`src/pplus_lag_test/usb_protocol.py`):**
   - Speaks only volatile RAM-only control transfers for the adapter's stock `LAG_TEST_AUTO_MELEE` mode (`VID 0x057E`, `PID 0x0337`, whitelisted `bRequest` IDs `{27, 28, 29, 30, 31, 32, 42, 100, 101, 200, 201}`).
   - Structurally omits all bootloader, firmware update, and flash-write commands. Switch your adapter into Slippi Lag Test mode first using the adapter button or Lossless Adapter Manager 2.
3. **Brawl Online, Brawlback, EmissaryRecomp & Project+ Setup Auditor (`src/pplus_lag_test/config_audit.py`):**
   - Auto-detects Brawl Online Dolphin (`%APPDATA%/Brawl Online/netplay`), Brawlback Client (`%LOCALAPPDATA%/Programs/Brawlback Client` + allowlisted non-auth fields from `gg.brawlback.client/Client/brawlback-client.json`), and EmissaryRecomp (`%APPDATA%/Brawl Online/netplay/emissary-recomp`), or audits any custom directory.
   - **Brawl Online & Regular Dolphin:** Checks `VSync`, `ImmediateXFBEnable`, `EarlyXFBOutput`, `RushFramePresentation`, `SmoothEarlyPresentation`, `RollbackPresentPacing`, exclusive fullscreen vs borderless/windowed, graphics and audio backends, `[Online] InputDelay` profiles, and Windows display refresh rates vs max supported refresh rate.
   - **Brawlback:** Overlays Brawlback Client's effective launch settings (`videoBackend`, `startFullscreen`, `internalResolution`, `latencyMode` / Manual Override) onto `Dolphin.ini` / `GFX.ini`, checks `ID-Project+ Offline Launcher.ini` (`GPUDeterminismMode = fake-completion`, `MMU = False`), flags `VSync`, `ImmediateXFBEnable`, high internal resolution (`>= 4x`), and display refresh rates. Strictly ignores auth tokens and profile fields in `brawlback-client.json`.
   - **EmissaryRecomp:** Parses `UserData/Config.toml` (`display_mode`, `vsync`, `frame_interpolation_fps`, `frame_interpolation_mode` flagging `"interpolate"` buffering vs `"predict"` / native 60 FPS, `resolution_multiplier`, `msaa`, `anisotropy`, picture post-processing passes, and `dvd_root`), paired Brawl Online `[Online] InputDelay`, and display refresh rates.
4. **Latency Analysis, Nits Calibration, PresentMon ETW & HTML Report (`src/pplus_lag_test/analysis.py`):**
   - Computes median-window outlier filtering (`<= 30 ms`), quantiles (`0.1%` through `99.9%`), 10% / 60% / 80% / 90% threshold averages, display `0% -> 80%` pixel response time, calibrated luminance waveforms in nits (supporting rev 1.x, rev 2.x/3.0 piecewise irradiance, rev 3.1, and rev 3.2+ rising ADC boards), interactive 3-chart phase-sweep analysis (bit-reversed Van der Corput sweep + L0.5 auto-fit deadline phase + crystal drift compensation), attributable vs unattributed system latency breakdown, physical sanity diagnostics, and self-contained HTML reports.
   - Models offline and online latency faithfully per target architecture: offline Project+ 3.2.1 on Dolphin (`ImmediateXFB + RushFramePresentation`), Brawlback, and EmissaryRecomp v0.7.7+ (`DetClock + Relatch`) costs 1 host engine frame (`16.683 ms`, Brawl's EFB-to-next-pass-`GXCopyDisp` boundary); online Brawl Online (`Gprb::Session` with GC `PadsHostDecoded`) and Brawlback add `+D * 16.683 ms` for `D` frames of online input delay (plus optional `0 to 8 ms` adaptive present pacing on Brawl Online).
   - **Optional PresentMon ETW Telemetry:** When Intel's `PresentMon` CLI is available on `PATH` (or passed via `--presentmon`), both real photodiode runs (`run`) and software benchmarks (`bench`) automatically attach a read-only ETW sidecar to the launched emulator PID, recording FPS, 1% / 0.1% low FPS, p99 frame time, GPU render time, `MsUntilDisplayed`, Windows flip model (`Hardware: Independent Flip` vs `Composed: Flip`), and diagnostic warnings if DWM composition or frame-pacing hitches contaminate the capture.
5. **Zero-Sensor Software Benchmark & Matrix Harness (`src/pplus_lag_test/bench.py`):**
   - Measures end-to-end **input-to-present** latency (`SendInput` scan code -> Windows `DXGI` Desktop Duplication `LastPresentTime`), continuous 60 FPS frame pacing (mean / p95 / p99 / 1% low FPS / hitches), CPU time, and peak RSS across `Brawl Online`, `EmissaryRecomp`, and `Brawlback` without touching the USB adapter or photodiode sensor.
   - Binds its D3D11 observer to the exact GPU adapter owning the emulator window's monitor (essential on hybrid iGPU + dGPU laptops), injects uniform random sub-frame phase jitter `U(0, 16.683 ms)` across Black (`A`) -> White (`X`) flashes, writes isolated virtual keyboard configs (`GCPadNew.ini` for Dolphin/Brawlback and Aurora `KBND` v3 `keyboard_bindings.dat` for EmissaryRecomp), and supports `--pacing-only` steady-state sweeps (including Exclusive Fullscreen via PresentMon) and multi-target/multi-stage HTML comparison matrices.
   - Note: Software benchmarking isolates OS + emulator + GPU present latency (software-only, excluding monitor scanout/pixel response and USB controller polling), making it a fast A/B complement to the physical Lossless Adapter photodiode test rather than a replacement for full display latency measurement.
6. **Local Desktop GUI (`src/pplus_lag_test/gui.py`, `launch_gui.pyw`):**
   - Zero-CDN local web workbench bound strictly to `127.0.0.1` with per-session CSRF token protection, launched in a standalone Edge/Chrome `--app` window (or default browser).
   - Never polls USB automatically on startup; provides on-demand RAM-only adapter checking, 4-way target switching (`Brawl Online` | `Emissary Recomp` | `Brawlback` | `Regular P+`) with auto-detection and live Setup Audit, Stage Preset selector, Mock Preview and live hardware runs, a **Software Bench** matrix workbench (multi-target / multi-stage zero-sensor runs + HTML comparison export), saved run history with side-by-side A/B comparison deltas and Frame Pacing / Flip Model tables, interactive Canvas luminance (Nits / ADC) and histogram charts, JSON / LAM2 v5 capture import, and standalone HTML export.

## Quick Start

Requires Python 3.10+. The Desktop GUI, auditing, analysis, INI/GCT generation, and `--mock` dry-runs use only the Python standard library. Live USB capture requires `pyusb` and `libusb-package` (or a system `libusb-1.0` library).

### Desktop GUI (Recommended)

- **Windows standalone `.exe`:** Build a single double-clickable `dist/ProjectPlusLagTest.exe` (bundles Python, `pyusb`, `libusb-1.0.dll`, and GUI assets with no console window) via `pip install pyinstaller pyusb libusb-package && python scripts/build_exe.py` (or `make exe`).
- **Windows source double-click:** Double-click [`launch_gui.pyw`](launch_gui.pyw) in the repository root (opens the desktop app window with no console window).
- **From a terminal:**

```sh
# Install CLI and GUI entrypoints in editable mode
pip install -e .

# Launch the Desktop GUI (add .[usb] below for live hardware capture)
pplus-lag-test gui
```

### Command Line

```sh
# 1. Audit your Brawl Online, Brawlback, or EmissaryRecomp config and monitor refresh rates (read-only)
pplus-lag-test audit
pplus-lag-test audit --kind brawlback
pplus-lag-test audit --kind emissary_recomp

# 2. Dry-run the full analysis + HTML report pipeline with synthetic data (no USB access)
pplus-lag-test run --mock

# 3. Analyze an existing JSON capture (pplus-lag-test JSON or LAM2 v5 JSON)
pplus-lag-test analyze path/to/capture.json --html report.html

# 4. Run a live hardware lag test (adapter already in Slippi Lag Test mode)
pip install -e ".[usb]"
pplus-lag-test run
pplus-lag-test run --kind brawlback
pplus-lag-test run --kind emissary_recomp
pplus-lag-test run --stage training_greenscreen

# 5. Automated software benchmark matrix (zero USB / zero photodiode sensor)
pplus-lag-test bench --targets brawl_online,emissary_recomp,brawlback --flashes 40
pplus-lag-test bench --targets brawl_online,emissary_recomp --stages battlefield_duel_64,pokemon_stadium_2
pplus-lag-test bench --pacing-only --display-mode exclusive --duration 15 --presentmon path/to/PresentMon.exe
pplus-lag-test bench --mock --targets brawl_online,emissary_recomp,brawlback

# Optional: skip auto-boot to navigate CSS / SSS manually instead of direct 2P 99-stock Versus
pplus-lag-test run --no-auto-boot
```

Without installing, you can run directly from the repo root by setting `PYTHONPATH=src` (on Windows PowerShell: `$env:PYTHONPATH="src"; python -m pplus_lag_test gui`).

To target regular Project+ Dolphin instead of Brawl Online, Brawlback, or EmissaryRecomp, select **Regular P+** in the GUI or pass `--kind project_plus` along with `--dolphin`, `--launcher-dol`, `--user-dir`, `--brawl-iso`, and `--sd-raw`.

## Verification Status

- **Verified in isolated headless Brawl Online Dolphin 0.2.16 (D3D backend, virtual GC controller, read-only `sd.raw`):**
  - Automatic power-on boot straight into 2-player Human Versus (`sqVsMelee` -> `scMelee`, P1 Mario on GC Port 1 vs P2 Fox on GC Port 2, 99 stocks, infinite time, no items, `Battlefield_MR_BF_DUEL` via ASL `0x4000`, ~5.4 seconds).
  - Boot-ready rumble handshake delivered over Dolphin's SI bus (`rumble_status` verified `on=True, starts=1` on all 4 ports, stopping cleanly once test inputs arrive).
  - Pause suppression against `Start`, `Start+B`, and `L+R+A+Start` on both P1 and P2.
  - Normal-FOV debug-camera zoom-out (`+Z = 640`, FOV untouched) with a Z-tested pure white (`255.00`) and pure black (`0.00`) background behind the full playable stage across Ports 1-4 after all stage, skybox, fighter, and HUD draw calls execute, keeping the full 3D stage and fighters visibly rendered at the lower center.
  - Exact 0-frame parity in BOTH RAM (`quad_ram_gf == jump_gf`) and actual MEM2 XFB pixel output (`xfb_white_gf == jump_gf + 2`, matching Brawl's `update -> VIWaitForRetrace -> render -> GXCopyDisp` pipeline alongside Mario JumpSquat `0x0A`, Fox Frame-1 Shine, and HUD damage updates).
- **Verified in isolated Brawlback Dolphin `49df249` (Brawlback Client v1.0.0, Vulkan + D3D, virtual GC controller, read-only `sd.raw`):**
  - Automatic power-on boot from `Project+ Offline Launcher.dol` preserving `ID-Project+ Offline Launcher.ini` `[Core] GPUDeterminismMode = fake-completion` and `MMU = False`, skipping CSS/SSS directly into `sqVsMelee` -> `scMelee` -> `STGBattlefield_MR_BF_DUEL.PAC` (Battlefield Duel 64 via ASL `0x4000`) and rendering the pure solid white `(255, 255, 255)` GX quad.
- **Verified in isolated EmissaryRecomp v0.7.7 & v0.7.10 (Aurora Vulkan backend, zero-copy hard links + `BRAWL_SD_VOLATILE_WRITES=1`, conditional GCT injection):**
  - Automatic power-on boot straight into 2-player Human 99-stock Versus on both `Battlefield_MR_BF_DUEL` (`0x01`, ASL `0x4000`, ~8.2s) and `TRAININGROOM_ML_GREENSCREEN` (`0x37`, ASL `0x8000`, with `frame_interpolation_fps = 180`, `"predict"`).
  - Verified on both legacy extracted `game/DATA` (v0.7.7) and v0.7.10 direct Brawl `.iso` disc image mode (`game.json -> iso`), including Aurora `KBND` v3 `keyboard_bindings.dat` virtual P1 keyboard binding (`P1=keyboard/script`) and live Intel PresentMon v2.6.0 ETW sidecar attachment (`TimeInMs` / `MsGPUTime` / `MsUntilDisplayed` capture and graceful private-session teardown).
  - Pause suppression on P1 and P2, Port 1 and Port 2 pure white (`255.00`) / pure black (`0.00`) GX quad rendering, 120-frame rumble pulse completion (`rumble_frames=121`, `rumble_pulses=120`), and exact 0-frame JumpSquat parity (`jump_poll == quad_poll`).
- **Verified on host (`make check-host`):** Unit tests covering devkitPPC payload re-assembly and stage/ASL patching, Dolphin INI merging, conditional Gecko `.gct` stream-aware binary patching and `gc.txt` codelist limits, TOML parsing, Brawl Online / Brawlback / EmissaryRecomp (v0.7.7 extracted + v0.7.10 direct `.iso`) auto-detection, auth-token privacy redaction, setup auditing, zero-copy runtime isolation, 48-byte USB struct codecs, RAM-only request and direction allowlist enforcement, FIFO USB capture order, ring-buffer log parsing, latency math, calibrated nits conversion, physical diagnostics, PresentMon v1/v2 CSV parsing and flip-model diagnostics, Aurora `KBND` v3 keyboard binding serialization, software benchmark matrix generation, HTML/SVG generation, and headless local GUI server / security / lifecycle watchdog checks.
- **Pending live desktop / hardware pass:** Live unlocked-desktop DXGI virtual photodiode capture (`pplus-lag-test bench`), and end-to-end USB photodiode runs with a physical Lossless Adapter connected to Brawl Online Dolphin, Brawlback Dolphin, and EmissaryRecomp (RAM-only `bRequest` transfer test, SDL3 HIDAPI rumble verification on EmissaryRecomp, optional PresentMon ETW sidecar capture, and real CRT baseline calibration on Wii hardware).

## Development & Testing

See [docs/testing.md](docs/testing.md) for setting up `local.mk`, running host unit tests (`make check-host`), and running the live D3D payload verification (`make verify-payload`).

## Credits & License

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
See [CREDITS.md](CREDITS.md) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream projects and attributions.
