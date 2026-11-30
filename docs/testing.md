# Testing and Harness Guide

This project uses two testing layers:

1. **Host tests (`make check-host`):** Pure-Python unit tests under `tests/host/` with no emulator or hardware required.
2. **Isolated Dolphin harness (`scripts/emu.py` + `scripts/harness.py`):** Drives Brawl Online's Dolphin build over its `--harness-port` JSON-over-TCP automation socket to boot Project+ 3.2.1, step frames deterministically, read memory, and capture screenshots without ever touching your main Brawl Online user directory or GameCube adapter.

## Setup (`local.mk`)

Copy `local.mk.example` to `local.mk` (git-ignored) and fill in your local paths:

- `PYTHON` - Python 3.10+ interpreter (standard library only).
- `DOLPHIN` - Path to an isolated copy of Brawl Online's Dolphin executable.
- `DOLPHIN_USER` - Isolated user folder for test runs.
- `LAUNCHER_DOL` - `Project+ Offline Launcher.dol` from the Project+ release.
- `BRAWL_ISO` - Your NTSC-U Super Smash Bros. Brawl (Rev 2, `RSBE01`) ISO.
- `SD_IMAGE` - Your isolated Project+ 3.2.1b `sd.raw`.

## Running Tests

```sh
# Host unit tests
make check-host

# Headless boot smoke test into stock Project+ 3.2.1 Training CSS
make boot-check
```

## Stepping and Reading in One Batch

`scripts/harness.py` speaks one JSON object per line over TCP on `127.0.0.1` (`status`, `wait_frame`, `pause`, `frame_advance`, `pad_set`, `pad_clear`, `pad_script`, `read_mem`, `screenshot`, `log_mark`). `Harness.batch` pipelines a frame advance and all subsequent memory reads in a single round trip.

## Hardware Safety for Unattended Runs

`scripts/emu.py` enforces the following guards on every automated launch:

- Forces `SIDevice0..3` strictly in `{0, 6}` (none or standard controller) and `SDL_JOYSTICK_HIDAPI_GAMECUBE = 0` so automated tests never grab a plugged-in GameCube or Lossless Adapter.
- Disables `Online.UPnP` and `NetPlay.UseUPNP`.
- Disables SD card folder sync and SD card writes by default.
- Checks free physical RAM and honors `EMU_HOLD_FILE` if present.
