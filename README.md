# Project+ Lossless Adapter Lag Test

Display and emulator latency testing suite for **Project+ 3.2.1** using the built-in photodiode lag tester on [Input Integrity's Lossless Adapter](https://www.input-integrity.com/).

Input Integrity's Lossless Adapter Manager 2 provides an automated lag test for Slippi Melee. This project is an open-source Project+ counterpart that runs against your existing **Brawl Online Dolphin**, **EmissaryRecomp**, **Brawlback**, or **Project+ Dolphin** install using the adapter's stock lag-test firmware - with no custom firmware and no redistribution or copying of game files.

## Quick Start

### Windows Standalone Executable (Recommended)

1. Download **`ProjectPlusLagTest.exe`** from the [Releases](https://github.com/skierrz/pplus-lag-test/releases) page (bundles Python, `pyusb`, `libusb-1.0.dll`, and the local desktop GUI).
2. Plug in your Lossless Adapter (direct rear motherboard USB port recommended) and close any running Dolphin, Brawlback, EmissaryRecomp, or Lossless Adapter Manager windows.
3. Double-click `ProjectPlusLagTest.exe` and select your target client (`Brawl Online`, `Emissary Recomp`, `Brawlback`, or `Regular P+`).
4. Click **Start Project+ Lag Test** (the button updates to **Start EmissaryRecomp Lag Test** or **Start Brawlback Lag Test** when those targets are selected). The app switches the adapter into stock Lag Test mode, boots Project+ straight into a 2-player 99-stock match with a zoomed-out stage above a pure white/black background, and sends the boot-ready rumble signal.
5. When the adapter LED turns solid white, hold the photodiode flat at **vertical center (`50%` height)** to the left or right of the tiny centered stage and press the adapter button to start sampling. Hold steady for ~20-30 seconds (or ~45 seconds for ~250 samples), press the button again to stop and save the run, then close the emulator to view your report. If the app switched the adapter mode automatically, it restores your previous mode (such as Switch/Dolphin) afterward.

### Running From Source (Python 3.10+)

The desktop GUI, setup auditor, analyzer, INI/GCT builders, and `--mock` dry-runs require only the Python standard library. Live USB capture requires `pyusb` and `libusb-package` (or a system `libusb-1.0` library).

```sh
# Install CLI and GUI entrypoints (include .[usb] for live hardware runs)
pip install -e ".[usb]"

# Launch the desktop GUI (or double-click launch_gui.pyw on Windows)
pplus-lag-test gui

# Build a standalone Windows dist/ProjectPlusLagTest.exe
pip install pyinstaller pyusb libusb-package
python scripts/build_exe.py
```

Without installing, run from the repository root with `PYTHONPATH=src` (PowerShell: `$env:PYTHONPATH="src"; python -m pplus_lag_test gui`).

## Supported Targets

| Target | Auto-Detected Path | Patch Injection | Config Audited |
| --- | --- | --- | --- |
| **Brawl Online Dolphin** | `%APPDATA%/Brawl Online/netplay` | Isolated temp User dir + conditional `[OnFrame]` INI (`sd.raw` read-only, `OfflineInputDelay = 0`) | `Dolphin.ini`, `GFX.ini`, `[Online] InputDelay` & `OfflineInputDelay`, monitors |
| **EmissaryRecomp** | `%APPDATA%/Brawl Online/netplay/emissary-recomp` | Isolated temp dir, hard-linked binaries & `sd.raw` (`BRAWL_SD_VOLATILE_WRITES=1`, `OfflineInputDelay = 0`), conditional Gecko `.gct` | `Config.toml` (`display_mode`, `vsync`, frame interpolation, scaling, `dvd_root`), paired `[Online] InputDelay` & `OfflineInputDelay`, monitors |
| **Brawlback** | `%LOCALAPPDATA%/Programs/Brawlback Client` | Isolated temp User dir + `[OnFrame]` INI (`sd.raw` read-only, preserves SD hash & `GPUDeterminismMode`) | `Dolphin.ini`, `GFX.ini`, `ID-Project+ Offline Launcher.ini`, non-auth fields in `brawlback-client.json`, monitors |
| **Regular Project+ Dolphin** | Manual path selection | Isolated temp User dir + conditional `[OnFrame]` INI (`sd.raw` read-only) | `Dolphin.ini`, `GFX.ini`, monitors |

Your main emulator User folder, saves, and `sd.raw` are never modified. On Dolphin targets, audio and GameCube Slot A memory cards are muted/disabled inside the temporary run copy.

## What It Measures and Reports

- **Photodiode Latency & Grade (`X / SSS..F`):** Computes outlier-filtered (`<= 30 ms` median window) 10% / 60% / 80% / 90% averages, `0.1%` through `99.9%` quantiles, and display `0% -> 80%` pixel response time. The letter grade evaluates your measured `base_0f_ms` directly (subtracting Brawl's 1-frame `16.683 ms` offline pad-thread / engine pipeline, plus any active rollback delay on Brawlback Active Rollback, or only the active rollback delay on Brawl Online 0.2.35+ Host Decode Active Rollback). Emulator and display settings in Setup Audit never alter the grade.
- **Console + CRT Parity & Brawl Online 0.2.35+ Projections:** Compares offline and projected online delay against Project+ 3.2.1 Wii + CRT best pad phase (`67.2 ms`, default), Project+ 3.2.1 Wii + CRT mean pad phase (`79.0 ms`), Melee Console + CRT + PDF (`58.2 ms`), Vanilla Brawl Wii + CRT (`83.9 ms`), or any custom millisecond target. Accounts for Brawl Online 0.2.35+ / EmissaryRecomp `0xFFE0` Frame-End Present (`1f` online with GC Host Decode matches raw offline, `Engine::ProfileDelayFrames()` adds `+1f` to Automatic profiles while Fixed delays stay as set) and isolates Brawl Online 0.2.36's `[Online] OfflineInputDelay` ("Same delay offline") to `0` during raw baseline runs while displaying your configured offline delay separately in the projection table.
- **Calibrated Nits Waveforms & Phase Sweep:** Converts raw ADC traces to nits across Lossless Adapter board revisions (rev 1.x, rev 2.x/3.0 piecewise irradiance, rev 3.1, rev 3.2+), displays interactive `10% / 60% / 80% / 90%` threshold crosshairs, sensitivity level and crystal drift (`ppm`), and an interactive 3-chart **Phase Sweep** (Van der Corput bit-reversed sweep with L0.5 deadline auto-fit and crystal drift compensation) to separate 59.94 Hz quantization from monitor refresh-beat jitter.
- **Setup Audit & Diagnostics:** Flags latency traps (`VSync`, `ImmediateXFBEnable`, `EarlyXFBOutput`, `RushFramePresentation`, `SmoothEarlyPresentation`, windowed vs fullscreen presentation, audio/graphics backends, EmissaryRecomp frame interpolation buffering, `[Online] OfflineInputDelay`, Windows display refresh rate vs monitor max), USB polling tiers, ambient-light / strobing checks, and running-emulator conflicts (including `WiiCompiled.exe`). Recognizes Brawl Online 0.2.35+ and EmissaryRecomp's Windows flip-model Borderless Fullscreen default (`Hardware: Independent Flip`).
- **Optional PresentMon ETW Telemetry:** If Intel `PresentMon` is on `PATH` (or passed via `--presentmon`), attaches read-only to the launched emulator PID to record FPS, 1% / 0.1% lows, p99 frame time, GPU render time, `MsUntilDisplayed`, and Windows flip mode (`Hardware: Independent Flip` vs `Composed: Flip`).
- **Zero-Sensor Software Benchmark:** `pplus-lag-test bench` (and the **Software Bench** GUI tab) measures OS + emulator + GPU input-to-present latency via `SendInput` + DXGI Desktop Duplication plus frame pacing across targets and stages without needing a USB adapter or photodiode. Useful for fast software A/B checks alongside full display tests.
- **Import, History & Export:** Saves JSON + self-contained HTML reports, imports existing `pplus-lag-test` or Lossless Adapter Manager 2 v5 JSON captures, supports side-by-side run comparison deltas, and lets you inspect collapsible adapter Core 0 / Core 1 logs.

## Stage Presets

Selectable in the GUI or via `--stage <key>` (patched via Project+ 3.2.1's Alt Stage Loader mask at `0x800B9EA2`):

| Preset Key | Stage | ID / ASL Mask | Best Used For |
| --- | --- | --- | --- |
| `dream_land_hd` | Dream Land HD (Default) | `0x2D` / `0x0000` | Realistic HD tournament stage load (heavy shaders and Whispy animations) |
| `pokemon_stadium_2` | Pokemon Stadium 2 (HD) | `0x2E` / `0x0000` | Standard HD tournament stage load |
| `final_destination` | Final Destination (HD) | `0x02` / `0x0000` | Heavy HD tournament stage load |
| `battlefield_duel_64` | Battlefield Duel 64 | `0x01` / `0x4000` | Low-poly static-sky baseline with low frame-time variance |
| `dream_land_64` | Dream Land 64 | `0x2D` / `0x4000` | N64 Dream Land alt with Whispy animations |
| `fd_64` | Final Destination 64 | `0x02` / `0x8000` | Low-poly FD without animated HD background |
| `training_greenscreen` | Training Greenscreen | `0x37` / `0x8000` | Minimal 1-object / 1-shader hardware floor test |

<details>
<summary><strong>Technical Architecture and Hardware Safety</strong></summary>

### Project+ 3.2.1 PowerPC Payload (`src/pplus_lag_test/ppc/lag_test_payload.s`)

Assembled into unused MEM1 scratch space (`0x80003900`, 366 words) and applied via 7 conditional RSBE01 rev 2 hooks:

- **Auto-boot (`0x8002D644`, `0x806DCE28`):** Syringe-safe hook (`+4` past prologue so `PPOnline.rel` hooks stay intact) redirects `sqBoot` straight to `sqVsMelee` -> `scMelee` (2P Human Mario vs Fox on GC Ports 1 & 2, 99 stocks, infinite time, no items, selected stage + ASL mask; defaults to Dream Land HD).
- **Pause suppression (`0x80110310..0x80110314`):** Blocks in-match pause so the adapter's stock setup macro cannot open pause menus.
- **Synchronous input latch (`0x800176A4`):** Latches Ports 1-4 buttons right after `ipPad::update` during `gfApplication::update` (`X` = pure white `#FFFFFF`, `A` = pure black `#000000`, `X` takes precedence).
- **Normal-FOV origin camera zoom-out (`0x80018778`):** Pulls Camera 0's eye straight back from origin in `+Z` (`eye = (0, 0, +1536)`, `target = (0, 0, 0)`) inside `gfCamera::calc` without touching Camera 0's stock FOV (`+0xD8`). The miniature 3D stage and fighters sit cleanly centered at origin while wide left, right, top, and bottom regions (including vertical center `y = 50%` on both sides) stay unobstructed.
- **Stage-above Z-tested background, outer matte & boot rumble (`0x800179B4`):** Runs at the end of `renderNormal` after all 3D stage, skybox, fighter, lighting, VFX, and HUD draw calls execute. Emits the boot-ready rumble pulse on Ports 1-4 (up to 10s, stopping early once test inputs arrive), draws a Camera-0 Z-tested (`GX_LESS`, Z-write off) `#FFFFFF` / `#000000` plane at `Z = -120.0f` behind the playable stage, and frames the centered stage window (`X in [-128, +128]`, `Y in [-80, +160]`) with 4 Z-test-off world-space matte quads at `Z = 0.0f` so outer skyboxes, distant islands, stadium bleachers, and HUD stay pure white/black while 100% of the stage's GPU workload still runs. Verified at exact `delta = 0` RAM + MEM2 XFB frame parity on P1 Mario JumpSquat (`0x0A`) and exact `delta = 0` RAM latch + screenshot parity on P2 Fox JumpSquat (`0x0A`).

### Lossless Adapter USB Safety (`src/pplus_lag_test/usb_protocol.py`)

- Never bundles, uploads, or flashes firmware binaries, kernels, profiles, or mode tables, and structurally omits BOOTSEL and arbitrary flash-write commands.
- Every vendor control transfer on `VID 0x057E / PID 0x0337` is allowlisted by both `bRequest` and transfer direction (`{27, 28, 29, 30, 31, 32, 42, 66, 100, 101, 200, 201}`).
- Automatic mode switching (default; disable with `--no-auto-switch`) reads the existing mode table in Configuration mode (`VID 0x2E8A / PID 0x102B`), writes only the 1-byte active mode index at `0x1C000`, and restores your previous mode (such as Switch/Dolphin) automatically when the run finishes. If you switch the adapter manually first and pass `--no-auto-switch`, only volatile RAM transfers are issued.
- The local desktop GUI binds strictly to `127.0.0.1` with per-session CSRF token and Origin checks and never opens USB automatically on startup.

</details>

<details>
<summary><strong>CLI Reference</strong></summary>

```sh
# Launch the local desktop GUI
pplus-lag-test gui

# Read-only config and monitor refresh audit
pplus-lag-test audit
pplus-lag-test audit --kind brawlback
pplus-lag-test audit --kind emissary_recomp

# Live hardware lag test (auto-switches adapter mode and restores on exit)
pplus-lag-test run
pplus-lag-test run --stage dream_land_hd
pplus-lag-test run --kind brawlback
pplus-lag-test run --kind emissary_recomp
pplus-lag-test run --no-auto-switch    # if adapter is already in Lag Test mode
pplus-lag-test run --no-auto-boot      # navigate CSS/SSS manually
pplus-lag-test run --mock              # synthetic end-to-end dry-run (no USB)

# Restore a Lossless Adapter back to Switch/Dolphin mode
pplus-lag-test restore-adapter

# Analyze any saved pplus-lag-test or Lossless Adapter Manager 2 v5 JSON capture to HTML
pplus-lag-test analyze path/to/capture.json --html report.html

# Zero-sensor software input-to-present & frame-pacing benchmark
pplus-lag-test bench --targets brawl_online,emissary_recomp,brawlback --flashes 40
pplus-lag-test bench --pacing-only --display-mode exclusive --duration 15 --presentmon path/to/PresentMon.exe
pplus-lag-test bench --mock --targets brawl_online,emissary_recomp,brawlback

# Export raw Dolphin [OnFrame] INI files (writes into <user_dir>/GameSettings) or patched Gecko RSBE01.gct
pplus-lag-test emit-ini path/to/User --stage dream_land_hd
pplus-lag-test emit-gct path/to/NETPLAY.GCT out.gct
```

For regular Project+ Dolphin, choose **Regular P+** in the GUI or pass `--kind project_plus` with `--dolphin`, `--launcher-dol`, `--user-dir`, `--brawl-iso`, and `--sd-raw`.

</details>

<details>
<summary><strong>Verification Status</strong></summary>

- **Verified on real hardware (Windows, Lossless Adapter rev 3.8 / program 5.2 + Brawl Online Dolphin 0.2.34, Exclusive Fullscreen Vulkan, 165 Hz, PresentMon ETW):**
  - Full automatic mode switch -> auto-boot -> rumble handshake -> white LED -> 250-sample Dream Land HD capture (`0` outliers, `999.2 Hz` USB polling, `41.75 ms` average80, `2.93 ms` 0-80% response, `5.11 ms` phase-sweep unwrapped spread, `99.9%` `Hardware: Independent Flip`) -> automatic restore to Switch/Dolphin mode.
- **Verified in isolated headless / automated emulator runs:**
  - **Brawl Online Dolphin (D3D, up to 0.2.36):** Live `verify_payload.py` on Dream Land HD, Pokemon Stadium 2, Final Destination, and Battlefield Duel 64 (auto-boot, stock FOV + origin `eye = (0, 0, +1536)` check, SI rumble ON->OFF on Ports 1-4, pause suppression on P1/P2, pure `255.0 / 0.0` left/right/top/bottom regions around the centered miniature stage, exact `delta = 0` RAM + MEM2 XFB JumpSquat parity on P1, RAM JumpSquat parity + screenshot toggle check on P2, and Ports 3-4 toggle with `X > A` precedence). Verified on Brawl Online `0.2.36` against both `User/Wii/sd.raw` and unified `pponline-sd/sd.raw` (`PPOnline.rel`) with `PPR_FRAME_END_TRACE` confirming steady-state `0xFFE0` Frame-End Present (`P <ts> 1`). All 7 stage presets visually verified via Dolphin screenshots.
  - **Brawlback Dolphin (v1.0.0 client, Vulkan + D3D):** Isolated boot from `Project+ Offline Launcher.dol` preserving `GPUDeterminismMode = fake-completion` and `MMU = False`, read-only `sd.raw`, direct boot to Battlefield Duel 64.
  - **EmissaryRecomp (v0.7.7 extracted disc & v0.7.10 direct `.iso`, Aurora Vulkan; config audited on v0.7.15):** Zero-copy hard-linked launch with conditional GCT injection, pause suppression, P1/P2 white/black toggle, rumble completion, exact 0-frame JumpSquat parity, Aurora `KBND` v3 virtual keyboard config, and PresentMon v2.6.0 ETW sidecar capture.
- **Verified on host (`make check-host`):** 83 unit tests covering devkitPPC payload byte-for-byte re-assembly, stage/ASL patching, INI and GCT binary patching, config auditing across all 4 targets (including Brawl Online `0.2.36` `ProfileInputDelay` + `ProfileDelayFrames`, `OfflineInputDelay`, and flip-model Borderless Fullscreen defaults), USB protocol struct codecs and safety guards, latency math, nits calibration, phase sweep, diagnostics, PresentMon silent lifecycle and CSV parsing, software bench, HTML reporting, and local GUI server security.
- **Not yet tested on physical hardware:** Live Lossless Adapter USB runs on Regular Project+ Dolphin, Brawlback Dolphin, EmissaryRecomp, macOS, and Linux; live unlocked-desktop DXGI virtual-photodiode `bench` runs; and direct photodiode measurements on physical Wii + CRT hardware (the `67.2 ms` / `79.0 ms` Wii + CRT presets are derived from Project+ 3.2.1's SI poll / VI / pad-thread pipeline and can be overridden with `--crt-reference-ms`).

</details>

## Development and Testing

See [docs/testing.md](docs/testing.md) for `local.mk` setup, running host unit tests (`make check-host`), and running live headless Dolphin payload verification (`make verify-payload`).

## Credits and License

Built on top of work across the Project+, Brawl, Melee, and controller-hardware communities - including [Input Integrity](https://www.input-integrity.com/), [Brawl Online](https://github.com/sarahkittyy/brawlonline.net), [Brawlback](https://github.com/Brawlback-Team/brawlback-client), [EmissaryRecomp](https://github.com/kalomaze/EmissaryRecomp), the [Project+ Development Team](https://projectplusgame.com/), [Project Slippi](https://github.com/project-slippi), [Dolphin Emulator](https://github.com/dolphin-emu/dolphin), and [doldecomp/brawl](https://github.com/doldecomp/brawl). See [CREDITS.md](CREDITS.md) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for full attributions.

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
