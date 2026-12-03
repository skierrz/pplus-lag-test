# Third-Party Notices

This repository does **not** redistribute any proprietary binaries, upstream emulators, game assets, or ROM/ISO data.

## Code Provenance in This Repository

- `src/pplus_lag_test/`:
  - Original clean-room Python host tooling and PowerPC assembly payload authored for this project (GPL-3.0-or-later).
  - Interoperates over USB with the stock RAM-only lag-test control requests of Input Integrity's Lossless Adapter (no firmware binaries or manager code copied or redistributed).
  - Brawl Online delay profile thresholds and config defaults in `config_audit.py` match Brawl Online's open-source `GameplaySession.h` and `MainSettings.cpp` (`sarahkittyy/brawlonline.net`, GPL-3.0-or-later).
  - Brawlback Client install layout, managed launch graphics/latency field names, and `vi_begin_field` whole-machine rollback metadata in `config_audit.py` / `analysis.py` match `Brawlback-Team/brawlback-client` (`lib.rs`, `bundled_dolphin.rs`, `managed-launch-v1.schema.json`, `game-configs/project-plus/game.json`).
  - EmissaryRecomp `KBND` v3 `keyboard_bindings.dat` binary layout in `bench.py` matches Aurora's open-source `lib/dolphin/pad/pad.cpp` serialization format in `kalomaze/EmissaryRecomp`.
  - RSBE01 rev 2 symbol addresses referenced in `ppc/lag_test_payload.s` and `ppc/lag_test_payload.ld` are verified against live Project+ 3.2.1 memory dumps and CC0 `doldecomp/brawl` symbol documentation.
- `scripts/harness.py`, `scripts/nav.py`, `scripts/emu.py`, `scripts/verify_payload.py`, `scripts/memdump.py`, `scripts/fatimage.py`, `scripts/fatls.py`, `scripts/fatput.py`, `scripts/sd-extract.py`, `scripts/shots.py`:
  - Original Python automation and inspection tooling authored by skier (GPL-3.0-or-later), adapted across skier's public Project+ projects.
  - Speaks Brawl Online Dolphin's `--harness-port` JSON-over-TCP protocol (`sarahkittyy/brawlonline.net`).
  - Character-select, stage-select, and fighter-entry memory offsets in `scripts/nav.py` and `scripts/verify_payload.py` were sourced from Brawl Online's `harness/ppharness/brawl.py` (which credits Orca for several addresses) and verified live on RSBE01 rev 2 / Project+ 3.2.1.

## External Software Referenced (Not Redistributed)

- **Input Integrity Lossless Adapter Manager 2** - Proprietary freeware by Arte ([input-integrity.com](https://www.input-integrity.com/)). Obtain directly from Input Integrity.
- **Brawl Online** - [github.com/sarahkittyy/brawlonline.net](https://github.com/sarahkittyy/brawlonline.net).
- **Brawlback** - [github.com/Brawlback-Team/brawlback-client](https://github.com/Brawlback-Team/brawlback-client). Not redistributed; users bring their own Brawlback Client installation, Brawl ISO, and Project+ SD card (BYOF).
- **EmissaryRecomp / BrawlRecompiled** - [github.com/kalomaze/EmissaryRecomp](https://github.com/kalomaze/EmissaryRecomp) (GPL-3.0, based on BrawlRecompiled). Not redistributed; users bring their own EmissaryRecomp installation and Brawl disc image / extracted files (BYOF).
- **Intel PresentMon** - [github.com/GameTechDev/PresentMon](https://github.com/GameTechDev/PresentMon) (MIT License). Optional external ETW frame-pacing / flip-model CLI; not redistributed (bring your own binary on `PATH` or via `--presentmon`).
- **Project+ Dolphin** - [github.com/Project-Plus-Development-Team/Project-Plus-Dolphin](https://github.com/Project-Plus-Development-Team/Project-Plus-Dolphin).
- **Project Slippi** - [github.com/project-slippi](https://github.com/project-slippi).
