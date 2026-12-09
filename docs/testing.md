# Testing and Harness Guide

This project uses two testing layers:

1. **Host tests (`make check-host`):** Pure-Python unit tests under `tests/host/` with no emulator or USB adapter required:
   - PowerPC payload re-assembly (`devkitPPC`), stage/ASL patching, Dolphin INI merging, and Gecko `.gct` stream-aware patching (`gc.txt` limits).
   - Auto-detection, auth-token redaction, setup auditing (including Brawl Online 0.2.36 `ProfileInputDelay`, `OfflineInputDelay`, and Borderless Fullscreen defaults), and isolated runtime preparation for Brawl Online, Brawlback, EmissaryRecomp (v0.7.7 extracted & v0.7.10+ direct `.iso`), and regular Project+ Dolphin.
   - USB protocol struct codecs, RAM-only `bRequest` / direction allowlists, Configuration-mode `0x1C000` mode-slot packet guards, and auto-switch / restore lifecycle.
   - Latency math, 1-frame host Brawl engine pipeline breakdown, setup grading, calibrated nits conversion, phase-sweep analysis, physical diagnostics, and HTML report generation.
   - PresentMon v1/v2 CSV parsing, Aurora `KBND` v3 serialization, software benchmark matrix generation, and headless local GUI server security & lifecycle watchdog checks (`test_gui.py`, `test_bench.py`).
2. **Isolated Dolphin harness (`scripts/emu.py`, `scripts/harness.py`, `scripts/verify_payload.py`):** Drives Brawl Online's Dolphin build over its `--harness-port` JSON-over-TCP automation socket to verify the Project+ 3.2.1 lag-test payload live on D3D without touching your main Brawl Online user directory or physical GameCube/Lossless Adapter.

## Setup (`local.mk`)

Copy `local.mk.example` to `local.mk` (git-ignored) and fill in your local paths:

- `PYTHON` - Python 3.10+ interpreter (standard library only).
- `DOLPHIN` - Path to an isolated copy of Brawl Online's Dolphin executable.
- `DOLPHIN_USER` - Isolated user folder for test runs.
- `LAUNCHER_DOL` - `Project+ Offline Launcher.dol` from Brawl Online / Project+.
- `BRAWL_ISO` - Your NTSC-U Super Smash Bros. Brawl (Rev 2, `RSBE01`) ISO.
- `SD_IMAGE` - Your isolated Project+ 3.2.1b `sd.raw`.

## Running Tests

```sh
# Host unit tests (no emulator or USB required)
make check-host

# Live headless D3D verification of the P+ 3.2.1 lag-test payload:
# auto-boot -> Dream Land HD (default) -> stock FOV origin zoom -> rumble -> pause suppression -> A/X white/black -> 0-frame JumpSquat parity
make verify-payload

# Headless boot smoke test into stock Project+ 3.2.1 Training CSS
make boot-check

# Audit your local Brawl Online Dolphin config and monitors (read-only)
make audit
```

## Stepping and Reading in One Batch

`scripts/harness.py` speaks one JSON object per line over TCP on `127.0.0.1` (`status`, `wait_frame`, `pause`, `frame_advance`, `pad_set`, `pad_clear`, `pad_script`, `read_mem`, `screenshot`, `log_mark`). `Harness.batch` pipelines a frame advance and all subsequent memory reads in a single round trip.

## Hardware Safety for Unattended Runs

`scripts/emu.py` enforces the following guards on every automated launch:

- Forces `SIDevice0..3` strictly in `{0, 6}` (none or standard controller) and `SDL_JOYSTICK_HIDAPI_GAMECUBE = 0` so automated tests never open a plugged-in GameCube or Lossless Adapter.
- Disables `Online.UPnP`, `NetPlay.UseUPNP`, and sets `Online.OfflineInputDelay = 0`.
- Disables SD card folder sync and SD card writes (`WiiSDCardAllowWrites = False`).
- Checks free physical RAM and honors `EMU_HOLD_FILE` if present.
