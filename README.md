# Project+ Lossless Adapter Lag Test

A work-in-progress latency testing suite for **Project+**, built around the hardware lag tester inside Input Integrity's **Lossless Adapter**.

Input Integrity's Lossless Adapter Manager 2 ships with a Slippi lag test that lets Melee players measure their exact end-to-end display and emulator latency against a real CRT, audit Dolphin settings, and inspect monitor light-response curves. Project+ does not have an equivalent workflow yet. This repository is the starting point for bringing that same kind of setup test to Project+.

## Goals

- **Brawl Online Project+ Dolphin first:** Target Brawl Online's Project+ 3.2.1b rollback Dolphin build first, since it is currently the public way to play Project+ rollback netplay.
- **Regular Project+ Dolphin down the line:** Design the measurement harness and latency breakdown cleanly enough to support standard Project+ Dolphin setups too.
- **Verify Project+ and rollback timing from source:** Slippi forces 2 frames of delay on top of game-state rollback, whereas Brawl Online uses emulator savestate rollback. Every frame-delay assumption, render-pipeline offset, and CRT baseline in this tool will be verified directly against Brawl Online, Project+ 3.2.1, and real measurements rather than assumed from Melee/Slippi.
- **No redistribution of third-party binaries or game files:** This repo only contains our own test harness, scripts, analysis code, and documentation. It never bundles Lossless Adapter Manager, Dolphin builds, Project+ SD cards, or Brawl ISOs.

## Current Status

Early repository scaffold and isolated Dolphin test harness. Next milestones:

1. Document the Lossless Adapter lag test workflow and USB/photodiode protocol.
2. Compare Brawl Online's input polling, frame delay, and presentation pipeline against Slippi and regular Project+ Dolphin.
3. Build the Project+ lag test trigger/scene and host-side measurement and audit runner.

## Development & Testing

See [docs/testing.md](docs/testing.md) for setting up `local.mk`, running host unit tests (`make check-host`), and driving an isolated Brawl Online Dolphin instance through `scripts/emu.py`.

## Credits & License

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
See [CREDITS.md](CREDITS.md) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream projects and attributions.
