# Source Layout (`src/pplus_lag_test/`)

- `ppc/lag_test_payload.s` and `ppc/lag_test_payload.ld`: PowerPC assembly payload for Project+ 3.2.1 (`RSBE01` rev 2) linked at unused MEM1 `0x80003900` (auto-boot to 2-player Human 99-stock infinite-time Versus on Final Destination, pause suppression, 2-second boot-ready rumble handshake, and frame-accurate white/black full-screen GX quad before `GXCopyDisp`).
- `payload.py`: Embedded assembled words, devkitPPC re-assembly helper, and Dolphin `[OnFrame]` GameSettings INI generator (`RSBE01.ini`, `00000000.ini`, `ID-<launcher_stem>.ini`).
- `config_audit.py`: Brawl Online and regular Project+ Dolphin setup auditor plus Windows display refresh rate inspection.
- `usb_protocol.py`: RAM-only USB control transfer codecs and client for the stock Lossless Adapter lag-test mode (no bootloader or flash-write commands), plus an offline mock adapter for tests.
- `analysis.py`: Outlier filtering, quantile and response-time statistics, calibrated luminance (nits) waveform conversion, physical sanity diagnostics, latency breakdown, Brawl Online offline/online projection model, JSON capture loader, and standalone HTML/SVG report renderer.
- `runner.py`: Isolated temporary Dolphin User directory setup (read-only `sd.raw`, zero 2 GB copy) and end-to-end test orchestrator.
- `gui.py` and `static/index.html`: Localhost-only (`127.0.0.1`) desktop GUI server with per-session CSRF token guards and zero-CDN interactive Canvas workbench (also launchable on Windows via `launch_gui.pyw` at the repo root).
- `cli.py` and `__main__.py`: CLI entrypoint (`gui`, `audit`, `run`, `analyze`, `emit-ini`).
