# Credits

This project builds on work and research across the Project+, Brawl, Melee, and controller-hardware communities. Every third-party project we interact with, learn from, or build on is listed here, and the exact file-level provenance record lives in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Input Integrity (Arte)

[Input Integrity](https://www.input-integrity.com/) designed the Lossless Adapter hardware, its integrated photodiode lag tester, and Lossless Adapter Manager 2. This project aims to interoperate cleanly with the Lossless Adapter's hardware lag-testing capability for Project+ players without redistributing Input Integrity's proprietary software.

## Brawl Online (sarahkittyy and contributors)

[Brawl Online](https://github.com/sarahkittyy/brawlonline.net) provides Project+ rollback netplay, EmissaryRecomp crossplay integration, and the `--harness-port` automation protocol used by our test harness. Several character-select and stage-select offsets in `scripts/nav.py` originate from Brawl Online's `harness/ppharness/brawl.py` (which in turn credits Orca for several addresses) and are verified live on Project+ 3.2.1.

## Brawlback (Brawlback Team)

[Brawlback](https://github.com/Brawlback-Team/brawlback-client) provides matchmaking and GekkoNet whole-machine rollback netplay for Brawl and Project+. This tool supports auditing and running latency tests against a user's existing local Brawlback Client installation (reading only non-sensitive graphics, path, and latency fields from `brawlback-client.json` and mounting `sd.raw` read-only so Brawlback's exact SD hash check stays intact) without copying or redistributing Brawlback binaries or game files.

## EmissaryRecomp (kalomaze) and BrawlRecompiled (JosiahG)

[EmissaryRecomp](https://github.com/kalomaze/EmissaryRecomp) (based on JosiahG's BrawlRecompiled) provides the native PC recompiled Super Smash Bros. Brawl engine integrated into Brawl Online. This tool supports auditing and running latency tests against a user's existing local EmissaryRecomp installation without copying or redistributing any game assets or engine binaries.

## Project+ Development Team

The [Project+ Development Team](https://projectplusgame.com/) maintains Project+ and [Project+ Dolphin](https://github.com/Project-Plus-Development-Team/Project-Plus-Dolphin).

## Project Slippi and Dolphin Emulator

The [Project Slippi](https://github.com/project-slippi) team and the [Dolphin Emulator](https://github.com/dolphin-emu/dolphin) contributors established the open-source Dolphin architecture and Melee netplay delay/latency measurement foundation that inspired Input Integrity's Slippi lag test.

## Brawl Decompilation & BrawlRE

The [doldecomp/brawl](https://github.com/doldecomp/brawl) (CC0) and BrawlRE communities documented the Brawl memory structures and symbols referenced when verifying Project+ 3.2.1 game state.
