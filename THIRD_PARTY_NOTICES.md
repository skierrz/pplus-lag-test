# Third-Party Notices

This repository does **not** redistribute any proprietary binaries, upstream emulators, game assets, or ROM/ISO data.

## Code Provenance in This Repository

- `scripts/harness.py`, `scripts/nav.py`, `scripts/emu.py`, `scripts/memdump.py`, `scripts/fatimage.py`, `scripts/fatls.py`, `scripts/fatput.py`, `scripts/sd-extract.py`, `scripts/shots.py`:
  - Original Python automation and inspection tooling authored by skier (GPL-3.0-or-later), adapted across skier's public Project+ projects.
  - Speaks Brawl Online Dolphin's `--harness-port` JSON-over-TCP protocol (`sarahkittyy/brawlonline.net`).
  - Character-select and stage-select memory offsets in `scripts/nav.py` were originally sourced from Brawl Online's `harness/ppharness/brawl.py` (which credits Orca for several addresses) and verified live on RSBE01 rev 2 / Project+ 3.2.1.

## External Software Referenced (Not Redistributed)

- **Input Integrity Lossless Adapter Manager 2** - Proprietary freeware by Arte ([input-integrity.com](https://www.input-integrity.com/)). Obtain directly from Input Integrity.
- **Brawl Online** - [github.com/sarahkittyy/brawlonline.net](https://github.com/sarahkittyy/brawlonline.net).
- **Project+ Dolphin** - [github.com/Project-Plus-Development-Team/Project-Plus-Dolphin](https://github.com/Project-Plus-Development-Team/Project-Plus-Dolphin).
- **Project Slippi** - [github.com/project-slippi](https://github.com/project-slippi).
