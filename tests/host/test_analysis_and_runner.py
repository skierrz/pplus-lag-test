"""Host unit tests for latency analysis, HTML report rendering, and isolated runner."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.analysis import (  # noqa: E402
    FRAME_MS,
    analyze_run,
    build_brawl_online_projections,
    build_brawlback_projections,
    compute_breakdown,
    linear_quantile,
    load_capture_json,
    render_html_report,
)
from pplus_lag_test.config_audit import parse_ini, parse_toml  # noqa: E402
from pplus_lag_test.payload import GCT_FOOTER, GCT_HEADER  # noqa: E402
from pplus_lag_test.runner import (  # noqa: E402
    RunOptions,
    build_report_from_capture,
    prepare_isolated_emissary_dir,
    prepare_isolated_user_dir,
    resolve_install,
    run_lag_test,
)
from pplus_lag_test.usb_protocol import (  # noqa: E402
    AdapterCapture,
    BinaryLogEntry,
    DynamicLagTesterData,
    LagTestRunInfo,
    MockAdapterClient,
    ModeSwitchState,
    StaticLagTesterData,
)


class AnalysisAndRunnerTests(unittest.TestCase):
    def test_linear_quantile(self):
        vals = [10.0, 20.0, 30.0, 40.0, 50.0]
        self.assertAlmostEqual(linear_quantile(vals, 0.0), 10.0)
        self.assertAlmostEqual(linear_quantile(vals, 0.5), 30.0)
        self.assertAlmostEqual(linear_quantile(vals, 0.25), 20.0)
        self.assertAlmostEqual(linear_quantile(vals, 1.0), 50.0)

    def test_analyze_run_outlier_filter_and_remanence(self):
        # 10 normal samples around 30.0 ms (300 ticks @ 100 us) + 1 huge 90 ms outlier (900 ticks)
        measures = [295, 297, 298, 299, 300, 300, 301, 302, 303, 305, 900]
        info = LagTestRunInfo(
            start_index=0,
            end_index=len(measures),
            delta10=-200,  # -20 ticks / 10 = -2.0 ms
            delta60=-60,   # -6 ticks / 10 = -0.6 ms
            delta90=50,    # +5 ticks / 10 = +0.5 ms
            delta_count=10,
            polling_rate=1000.0,
            index_chart1=0,
            index_chart2=1,
            index_chart3=2,
            index_chart4=3,
            microseconds_between_adc_reads=100,
            number_of_initial_iterations=2,
            black_to_white=1,
            total_length_of_an_initial_iteration_in_us=500000,
            total_length_of_a_steady_state_iteration_in_us=150000,
        )
        res = analyze_run(info, measures, added_delay_frames=0)
        self.assertEqual(res.nb_measures, 10)
        self.assertEqual(res.outliers_excluded, 1)
        self.assertAlmostEqual(res.average80_ms, 30.0, places=3)
        self.assertAlmostEqual(res.average10_ms, 28.0, places=3)
        self.assertAlmostEqual(res.average60_ms, 29.4, places=3)
        self.assertAlmostEqual(res.average90_ms, 30.5, places=3)
        # resp = (30 - 28) + (29.4 - 28)/6 = 2.0 + 0.2333 = 2.2333 ms
        self.assertAlmostEqual(res.response_0_80_ms, 2.0 + 1.4 / 6.0, places=3)

        bd = compute_breakdown(res, refresh_hz=240)
        self.assertAlmostEqual(bd.display_scanout_ms, 500.0 / 240.0, places=3)
        self.assertAlmostEqual(bd.usb_polling_ms, 0.5, places=3)

    def test_brawl_online_projections(self):
        # Auto Normal with 0.2.35+ Frame-End Present (engine_profile_frames=1):
        # - Low ping (40 ms): ProfileInputDelay=1 + 1 = 2f -> w/ Host Decode = offline + (2-1)f = offline + 1f;
        #   No Host Decode (real Wii Remote, EngineProfileFrames=0): 1f -> offline + 1f.
        # - Mid ping (90 ms): ProfileInputDelay=2 + 1 = 3f -> w/ Host Decode = offline + 2f; No Host Decode = offline + 2f.
        rows = build_brawl_online_projections(
            40.0, configured_input_delay=0, rollback_present_pacing=True
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].delay_frames, 0)
        self.assertEqual(rows[1].delay_frames, 2)
        self.assertAlmostEqual(rows[1].projected_with_host_decode_ms, 40.0 + FRAME_MS, places=2)
        self.assertAlmostEqual(rows[1].projected_no_host_decode_ms, 40.0 + FRAME_MS, places=2)
        self.assertEqual(rows[2].delay_frames, 3)
        self.assertAlmostEqual(rows[2].projected_with_host_decode_ms, 40.0 + 2.0 * FRAME_MS, places=2)
        self.assertAlmostEqual(rows[2].projected_no_host_decode_ms, 40.0 + 2.0 * FRAME_MS, places=2)

        # Fixed 2f ("Match Offline") + configured OfflineInputDelay = 1f:
        #   Row 1 shows saved OfflineInputDelay = 1f (offline + 1f), matching Online 2f w/ Host Decode!
        rows_fix2 = build_brawl_online_projections(
            40.0,
            configured_input_delay=2,
            configured_offline_delay_frames=1,
            rollback_present_pacing=True,
        )
        self.assertEqual(len(rows_fix2), 5)
        self.assertIn("OfflineInputDelay = 1f", rows_fix2[1].scenario)
        self.assertAlmostEqual(rows_fix2[1].projected_with_host_decode_ms, 40.0 + FRAME_MS, places=2)
        self.assertEqual(rows_fix2[2].delay_frames, 2)
        self.assertAlmostEqual(rows_fix2[2].projected_with_host_decode_ms, 40.0 + FRAME_MS, places=2)
        self.assertAlmostEqual(rows_fix2[2].projected_no_host_decode_ms, 40.0 + 2.0 * FRAME_MS, places=2)

        # Fixed 0f (-3): Online 0f with Host Decode is 1 frame FASTER than raw offline!
        rows_fix0 = build_brawl_online_projections(40.0, configured_input_delay=-3)
        self.assertEqual(rows_fix0[1].delay_frames, 0)
        self.assertAlmostEqual(rows_fix0[1].projected_with_host_decode_ms, 40.0 - FRAME_MS, places=2)
        self.assertAlmostEqual(rows_fix0[1].projected_no_host_decode_ms, 40.0, places=2)

    def test_rev2_irradiance_nits_sensitivity_and_phase_sweep(self):
        from pplus_lag_test.analysis import (
            adc_to_nits,
            compute_phase_sweep,
            eager_sweep_phases_ms,
            max_sensitivity_level,
        )

        # Max sensitivity levels across board revisions
        self.assertEqual(max_sensitivity_level(0), 0)
        self.assertEqual(max_sensitivity_level(0x0100), 1)
        self.assertEqual(max_sensitivity_level(0x0201), 4)
        self.assertEqual(max_sensitivity_level(0x0301), 4)
        self.assertEqual(max_sensitivity_level(0x0302), 2)
        self.assertEqual(max_sensitivity_level(0x0308), 2)

        # Rev 2.x (0x0201 = 513) & Rev 3.0 (0x0300 = 768) piecewise irradiance calibration
        nits_rev2_quad = adc_to_nits(4020, 0, 513)  # inv=75 <= 105-16 (quadratic region)
        nits_rev2_blend = adc_to_nits(3990, 0, 513)  # inv=105 (exact blend midpoint)
        nits_rev2_aff = adc_to_nits(3500, 0, 513)  # inv=595 >= 105+16 (affine region)
        nits_rev30 = adc_to_nits(3500, 0, 768)
        self.assertGreater(nits_rev2_quad, 0.0)
        self.assertGreater(nits_rev2_blend, nits_rev2_quad)
        self.assertGreater(nits_rev2_aff, nits_rev2_blend)
        # Rev 3.0 factor / Rev 2.x factor (excluding 55/54) > 1.3
        self.assertGreater(nits_rev30, nits_rev2_aff)
        # High-sensitivity cfg >= 4 uses affine branch directly
        self.assertGreater(adc_to_nits(3000, 4, 513), 0.0)

        # Phase sweep L0.5 auto-fit collapses synthetic 16.683 ms quantization sawtooth
        true_lag = 42.0
        dl_true = 6.5
        n = 64
        phases = eager_sweep_phases_ms(n, period_us=16683)
        ticks = []
        for i in range(n):
            neg_p = ((phases[i] % FRAME_MS) - FRAME_MS) % FRAME_MS
            # Exact truncated neg_mod:
            import math
            np_ = math.fmod(math.fmod(phases[i], FRAME_MS) - FRAME_MS, FRAME_MS)
            off = math.fmod(math.fmod(np_ - dl_true, FRAME_MS) - FRAME_MS, FRAME_MS)
            y = true_lag - off - FRAME_MS / 2.0
            ticks.append(int(round(y * 10.0)))
        run_info = LagTestRunInfo(
            start_index=0,
            end_index=n,
            delta10=-20 * n,
            delta60=-6 * n,
            delta90=5 * n,
            delta_count=n,
            polling_rate=1000.0,
            index_chart1=1,
            index_chart2=2,
            index_chart3=3,
            index_chart4=4,
            microseconds_between_adc_reads=100,
            number_of_initial_iterations=4,
            black_to_white=1,
            total_length_of_an_initial_iteration_in_us=216883,
            total_length_of_a_steady_state_iteration_in_us=183516,
        )
        ps = compute_phase_sweep(run_info, ticks, milli_per_sof=1.0)
        self.assertIsNotNone(ps)
        assert ps is not None
        self.assertLess(ps["projected_spread_10_90_ms"], 0.5)
        self.assertAlmostEqual(ps["projected_median_ms"], true_lag, delta=0.4)

    def test_prepare_isolated_user_dir_skips_sd_raw_and_sets_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_user = root / "src_user"
            (src_user / "Config").mkdir(parents=True)
            (src_user / "Wii").mkdir(parents=True)
            (src_user / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = False\n", encoding="utf-8")
            # Source Dolphin.ini with UTF-8 BOM, duplicate key, and repeated [Core] section
            (src_user / "Config" / "Dolphin.ini").write_bytes(
                b"\xef\xbb\xbf[Core]\n"
                b"WiiSDCardAllowWrites = True\n"
                b"WiiSDCardAllowWrites = True\n"
                b"[Core]\n"
                b"WiiSDCardAllowWrites = True\n"
                b"WiiSDCardEnableFolderSync = True\n"
                b"[Online]\n"
                b"InputDelay = 2\n"
                b"OfflineInputDelay = 2\n"
            )
            (src_user / "Wii" / "sd.raw").write_bytes(b"BIG_SD_IMAGE_DO_NOT_COPY")
            (src_user / "Wii" / "SYSCONF").write_bytes(b"sysconf")

            launcher = root / "Project+ Offline Launcher.dol"
            iso = root / "brawl.iso"
            sd = root / "real_sd.raw"
            launcher.write_bytes(b"dol")
            iso.write_bytes(b"iso")
            sd.write_bytes(b"sd")

            dst_user = root / "tmp_user"
            prepare_isolated_user_dir(
                src_user,
                dst_user,
                launcher_dol=launcher,
                brawl_iso=iso,
                sd_raw=sd,
                use_real_adapter=True,
            )
            self.assertFalse((dst_user / "Wii" / "sd.raw").exists())
            self.assertTrue((dst_user / "Wii" / "SYSCONF").is_file())
            self.assertTrue((dst_user / "GameSettings" / "ID-Project+ Offline Launcher.ini").is_file())
            raw_dolphin_ini = (dst_user / "Config" / "Dolphin.ini").read_text(encoding="utf-8")
            self.assertEqual(raw_dolphin_ini.count("WiiSDCardAllowWrites"), 1)
            self.assertEqual(raw_dolphin_ini.count("WiiSDCardEnableFolderSync"), 1)
            ini = parse_ini(dst_user / "Config" / "Dolphin.ini")
            self.assertEqual(ini["Core"]["WiiSDCardAllowWrites"], "False")
            self.assertEqual(ini["Core"]["WiiSDCardEnableFolderSync"], "False")
            self.assertEqual(ini["Core"]["SIDevice0"], "12")
            self.assertEqual(ini["Core"]["AdapterRumble0"], "True")
            # Brawl Online 0.2.36+ OfflineInputDelay must be forced to 0 in isolated temp config
            self.assertEqual(ini["Online"]["OfflineInputDelay"], "0")
            # Source Dolphin.ini must remain untouched
            self.assertEqual(parse_ini(src_user / "Config" / "Dolphin.ini")["Online"]["OfflineInputDelay"], "2")

    def test_run_lag_test_validates_paths_before_touching_usb(self):
        class TrackingClient(MockAdapterClient):
            def connect(self) -> None:
                raise AssertionError("USB adapter must not be connected when Dolphin paths are missing!")

        opts = RunOptions(
            install_kind="project_plus",
            dolphin_exe=Path("/nonexistent/Dolphin.exe"),
            mock_adapter=False,
            skip_dolphin_launch=False,
        )
        with self.assertRaises(FileNotFoundError):
            run_lag_test(opts, client=TrackingClient(), log=lambda _: None)

        opts_em = RunOptions(
            install_kind="emissary_recomp",
            dolphin_exe=Path("/nonexistent/WiiCompiled.exe"),
            user_dir=Path("/nonexistent/UserData"),
            emissary_game_dir=Path("/nonexistent/game/DATA"),
            sd_raw=Path("/nonexistent/sd.raw"),
            mock_adapter=False,
            skip_dolphin_launch=False,
        )
        with self.assertRaises(FileNotFoundError):
            run_lag_test(opts_em, client=TrackingClient(), log=lambda _: None)

    def test_prepare_isolated_emissary_dir_hardlinks_and_patches_gct(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ver = root / "versions" / "v0.7.7"
            ud = root / "UserData"
            game = root / "game" / "DATA"
            ver.mkdir(parents=True)
            (ver / "Sys").mkdir()
            (ver / "Sys" / "regions.txt").write_text("ok", encoding="utf-8")
            (ud / "Codes").mkdir(parents=True)
            (ud / "NAND").mkdir(parents=True)
            (ud / "Cache").mkdir(parents=True)
            game.mkdir(parents=True)

            exe = ver / "WiiCompiled.exe"
            dll = ver / "engine_usa.dll"
            sd = ud / "sd.raw"
            exe.write_bytes(b"exe_bytes")
            dll.write_bytes(b"dll_bytes")
            sd.write_bytes(b"sd_card_bytes")
            (ud / "Cache" / "pipeline_cache.bin").write_bytes(b"cache")
            (ud / "automatic-graphics-api.txt").write_text("direct3d12\n", encoding="utf-8")
            # Place a fake sd.raw inside NAND to verify it is excluded from copytree
            (ud / "NAND" / "sd.raw").write_bytes(b"DO_NOT_COPY_NAND_SD")
            (ud / "NAND" / "save.bin").write_bytes(b"save")
            (ud / "Config.toml").write_bytes(
                (
                    "\ufeff[paths] # user section comment\n"
                    '"dvd_root" = "C:/old/path"\n'
                    "[video]\n"
                    'display_mode = "exclusive"\n'
                    "frame_interpolation_fps = 180\n"
                ).encode("utf-8")
            )
            base_gct = GCT_HEADER + b"\x04\x00\x10\x00\x60\x00\x00\x00" + GCT_FOOTER
            (ud / "Codes" / "RSBE01.gct").write_bytes(base_gct)
            (ud / "Codes" / "gc.txt").write_text(
                "RSBE??:\ncodeliststart = 80566528\ncodelistend = 80580000\nhooktype = 7\n",
                encoding="utf-8",
            )

            target = root / "isolated"
            out_exe, recomp_dir, env = prepare_isolated_emissary_dir(
                exe,
                ud,
                target,
                emissary_game_dir=game,
                sd_raw=sd,
                stage_preset="training_greenscreen",
                use_real_adapter=True,
            )
            # Zero-copy hard link verification (same inode / file index)
            self.assertEqual(out_exe.stat().st_ino, exe.stat().st_ino)
            self.assertEqual((recomp_dir / "engine_usa.dll").stat().st_ino, dll.stat().st_ino)
            self.assertEqual((recomp_dir / "UserData" / "sd.raw").stat().st_ino, sd.stat().st_ino)
            self.assertTrue((recomp_dir / "portable.txt").is_file())
            self.assertEqual(env["BRAWL_SD_VOLATILE_WRITES"], "1")
            self.assertTrue(Path(env["BRAWL_ONLINE_CORE"]).is_dir())

            # Config.toml keeps user video settings while pinning read-only dvd_root without duplicate tables/keys
            raw_cfg = (recomp_dir / "UserData" / "Config.toml").read_text(encoding="utf-8")
            self.assertEqual(raw_cfg.count("[paths]"), 1)
            self.assertEqual(raw_cfg.count("dvd_root"), 1)
            cfg = parse_toml(recomp_dir / "UserData" / "Config.toml")
            self.assertEqual(Path(cfg["paths"]["dvd_root"]).resolve(), game.resolve())
            self.assertEqual(cfg["video"]["display_mode"], "exclusive")
            self.assertEqual(cfg["video"]["frame_interpolation_fps"], 180)
            # NAND excluded sd.raw while keeping save.bin, and copied automatic-graphics-api.txt
            self.assertFalse((recomp_dir / "UserData" / "NAND" / "sd.raw").exists())
            self.assertTrue((recomp_dir / "UserData" / "NAND" / "save.bin").is_file())
            self.assertTrue((recomp_dir / "UserData" / "automatic-graphics-api.txt").is_file())

            # Patched GCT contains training_greenscreen ASL/stage words and is larger than base
            patched_gct = (recomp_dir / "UserData" / "Codes" / "RSBE01.gct").read_bytes()
            self.assertGreater(len(patched_gct), len(base_gct))
            self.assertIn(b"\x63\x25\x80\x00", patched_gct)
            self.assertIn(b"\x38\x80\x00\x37", patched_gct)

            # Core Dolphin.ini enables GC adapters + rumble, forces OfflineInputDelay = 0, and has no user.json
            core_ini = parse_ini(Path(env["BRAWL_ONLINE_CORE"]) / "Config" / "Dolphin.ini")
            self.assertEqual(core_ini["Core"]["SIDevice0"], "12")
            self.assertEqual(core_ini["Core"]["AdapterRumble0"], "True")
            self.assertEqual(core_ini["Online"]["OfflineInputDelay"], "0")
            self.assertFalse((Path(env["BRAWL_ONLINE_CORE"]) / "Online" / "user.json").exists())

    def test_run_lag_test_aborts_before_usb_when_gct_prep_fails(self):
        class NeverTouchUsbClient(MockAdapterClient):
            def connect(self) -> None:
                raise AssertionError("USB adapter must not be connected if isolated runtime prep fails!")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / "WiiCompiled.exe"
            ud = root / "UserData"
            game = root / "game" / "DATA"
            sd = root / "sd.raw"
            (ud / "Codes").mkdir(parents=True)
            game.mkdir(parents=True)
            exe.write_bytes(b"exe")
            sd.write_bytes(b"sd")
            # Corrupt GCT (bad header) triggers ValueError during isolated prep
            (ud / "Codes" / "RSBE01.gct").write_bytes(b"\x00" * 16)
            opts = RunOptions(
                install_kind="emissary_recomp",
                dolphin_exe=exe,
                user_dir=ud,
                emissary_game_dir=game,
                sd_raw=sd,
                mock_adapter=False,
                skip_dolphin_launch=False,
            )
            with self.assertRaises(ValueError):
                run_lag_test(opts, client=NeverTouchUsbClient(), log=lambda _: None)

    def test_mock_end_to_end_run_and_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            opts = RunOptions(
                output_dir=out_dir,
                mock_adapter=True,
                skip_dolphin_launch=True,
            )
            logs: list[str] = []
            report, json_path, html_path = run_lag_test(
                opts, client=MockAdapterClient(mean_latency_ms=35.0), log=logs.append
            )
            self.assertTrue(json_path.is_file())
            self.assertTrue(html_path.is_file())
            html_txt = html_path.read_text(encoding="utf-8")
            self.assertIn("<svg", html_txt)
            self.assertIn("Project+ Lossless Adapter Lag Test Report", html_txt)

            # Verify JSON capture reload roundtrip
            cap, meta = load_capture_json(json_path)
            self.assertEqual(meta["source_format"], "pplus_lag_test")
            self.assertEqual(len(cap.runs), 1)
            self.assertEqual(len(cap.measures_by_run[0]), 100)

            # Verify LAM2 v5 JSON import compatibility
            lam2_sample = {
                "staticLagTesterData": {
                    "bootloaderVersionBcd": 260,
                    "boardRevisionBcd": 771,
                    "lagTestProgramVersionBcd": 1282,
                },
                "dynamicLagTesterData": {
                    "milliPerSoF": 1.0,
                    "maxIndex": 4,
                    "photoConfigId": 1,
                },
                "lagTestRunInfo": {
                    "startIndex": 0,
                    "endIndex": 5,
                    "delta10": -50,
                    "delta60": -10,
                    "delta90": 10,
                    "deltaCount": 5,
                    "pollingRate": 1000.0,
                    "indexChart1": 0,
                    "indexChart2": 1,
                    "indexChart3": 2,
                    "indexChart4": 3,
                    "microsecondsBetweenAdcReads": 100,
                    "numberOfInitialIterations": 2,
                    "blackToWhite": 1,
                    "totalLengthOfAnInitialIterationInUs": 500000,
                    "totalLengthOfASteadyStateIterationInUs": 150000,
                },
                "measures": [310, 315, 320, 325, 330],
                "monitorResponses": [{"measureIndex": 0, "data": [700, 1200, 2400, 2800]}],
            }
            lam2_file = Path(td) / "lam2_sample.txt"
            lam2_file.write_text(json.dumps(lam2_sample), encoding="utf-8")
            cap2, meta2 = load_capture_json(lam2_file)
            self.assertEqual(meta2["source_format"], "lam2_v5")
            res2 = analyze_run(cap2.runs[0], cap2.measures_by_run[0])
            self.assertAlmostEqual(res2.average80_ms, 32.0, places=3)

    def test_build_brawlback_projections_and_html_report(self):
        # Auto (Safe) mode: offline 0f + 1f/2f/3f additive whole-machine tiers (no -1f host-decode)
        rows = build_brawlback_projections(
            40.0,
            latency_mode="safe",
            override_enabled=False,
            target_emulator="Brawlback Dolphin 1.0.0",
            stage_label="Battlefield Duel 64",
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].delay_frames, 0)
        self.assertAlmostEqual(rows[0].projected_no_host_decode_ms, 40.0, places=3)
        self.assertEqual(rows[1].delay_frames, 1)
        self.assertAlmostEqual(rows[1].projected_no_host_decode_ms, 40.0 + FRAME_MS, places=3)
        self.assertAlmostEqual(rows[1].projected_with_host_decode_ms, 40.0 + FRAME_MS, places=3)

        # Manual Override mode: configured override row included without duplicating 2f
        rows_ov = build_brawlback_projections(
            40.0,
            override_enabled=True,
            override_delay=2,
            override_rollback=4,
        )
        self.assertEqual([r.delay_frames for r in rows_ov], [0, 2, 1, 3])
        self.assertIn("Configured Override (2f delay / 4f rollback)", rows_ov[1].scenario)

        # Manual Override clamping must stay consistent between scenario and notes
        rows_clamped = build_brawlback_projections(
            40.0,
            override_enabled=True,
            override_delay=99,
            override_rollback=0,
        )
        self.assertIn("60f delay / 1f rollback", rows_clamped[1].scenario)
        self.assertIn("60f delay / 1f rollback", rows_clamped[1].notes)

        # HTML rendering for Brawlback uses GekkoNet Whole-Machine Rollback heading, not Host Decode
        cap = MockAdapterClient(mean_latency_ms=40.0).collect_capture()
        rep = build_report_from_capture(
            cap,
            None,
            target_emulator="Brawlback Dolphin 1.0.0",
            include_online_projections=True,
        )
        html_txt = render_html_report(rep)
        self.assertIn("Brawlback Online Latency Projections (GekkoNet Whole-Machine Rollback)", html_txt)
        self.assertNotIn("Est. Online (w/ Host Decode)", html_txt)

    def test_prepare_isolated_user_dir_preserves_brawlback_gamesettings_and_overrides(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src_user"
            dst = root / "dst_user"
            (src / "Config").mkdir(parents=True)
            (src / "GameSettings").mkdir(parents=True)
            (src / "Wii").mkdir(parents=True)
            (src / "Config" / "Dolphin.ini").write_text("[DSP]\nVolume = 8\n", encoding="utf-8")
            # Include BOM, safe [Core] keys, AND unsafe LocalGame keys/patches that MUST be stripped
            (src / "GameSettings" / "ID-Project+ Offline Launcher.ini").write_bytes(
                (
                    "\ufeff[OnFrame]\n$[P+] Music Off\n0x90E60F34:dword:0x00000000\n"
                    "[OnFrame_Enabled]\n$[P+] Music Off\n"
                    "[Gecko_Enabled]\n$Evil Third Party Code\n"
                    "[Video_Settings]\nInternalResolution = 8\n"
                    "[Core]\nGPUDeterminismMode = fake-completion\nMMU = False\n"
                    "WiiSDCardAllowWrites = True\nSIDevice0 = 12\nEmulationSpeed = 2.0\n"
                ).encode("utf-8")
            )
            (src / "Wii" / "sd.raw").write_bytes(b"DO_NOT_COPY")
            iso = root / "brawl.iso"
            sd = root / "sd.raw"
            dol = root / "Project+ Offline Launcher.dol"
            iso.write_bytes(b"iso")
            sd.write_bytes(b"sd")
            dol.write_bytes(b"dol")

            prepare_isolated_user_dir(
                src,
                dst,
                launcher_dol=dol,
                brawl_iso=iso,
                sd_raw=sd,
                use_real_adapter=True,
                gfx_backend="Vulkan",
                fullscreen=True,
                internal_resolution=3,
                aspect_ratio=5,
            )
            self.assertFalse((dst / "Wii" / "sd.raw").exists())
            d_ini = parse_ini(dst / "Config" / "Dolphin.ini")
            g_ini = parse_ini(dst / "Config" / "GFX.ini")
            self.assertEqual(d_ini["Core"]["GFXBackend"], "Vulkan")
            self.assertEqual(d_ini["Core"]["WiiSDCardAllowWrites"], "False")
            self.assertEqual(d_ini["Core"]["SIDevice0"], "12")
            self.assertEqual(d_ini["Display"]["Fullscreen"], "True")
            self.assertEqual(g_ini["Settings"]["InternalResolution"], "3")
            self.assertEqual(g_ini["Settings"]["AspectRatio"], "5")

            gs_text = (dst / "GameSettings" / "ID-Project+ Offline Launcher.ini").read_text(encoding="utf-8")
            self.assertIn("GPUDeterminismMode = fake-completion", gs_text)
            self.assertIn("MMU = False", gs_text)
            self.assertIn("$Project+ Lossless Adapter Lag Test", gs_text)
            # Unsafe LocalGame overrides & third-party patches MUST NOT leak into isolated GameSettings
            self.assertNotIn("WiiSDCardAllowWrites", gs_text)
            self.assertNotIn("SIDevice0", gs_text)
            self.assertNotIn("EmulationSpeed", gs_text)
            self.assertNotIn("Video_Settings", gs_text)
            self.assertNotIn("Evil Third Party Code", gs_text)
            self.assertNotIn("Music Off", gs_text)

            # Bool values must never be coerced into GFX.ini integer settings
            dst2 = root / "dst_user_bool"
            prepare_isolated_user_dir(
                None,
                dst2,
                launcher_dol=dol,
                brawl_iso=iso,
                sd_raw=sd,
                internal_resolution=True,  # type: ignore[arg-type]
                aspect_ratio=True,  # type: ignore[arg-type]
            )
            self.assertFalse((dst2 / "Config" / "GFX.ini").exists())

            # Portable Brawlback resolve_install falls back to Dolphin/Launcher + Dolphin.ini + Wii/sd.raw
            port_bb = root / "portable_bb"
            port_dolphin = port_bb / "Dolphin"
            port_user = port_dolphin / "User"
            (port_dolphin / "Launcher").mkdir(parents=True)
            (port_user / "Config").mkdir(parents=True)
            (port_user / "Wii").mkdir(parents=True)
            (port_dolphin / "Dolphin.exe").write_bytes(b"exe")
            (port_dolphin / "Launcher" / "Project+ Offline Launcher.dol").write_bytes(b"dol")
            (port_user / "Wii" / "sd.raw").write_bytes(b"sd")
            (port_user / "Config" / "Dolphin.ini").write_text(
                f"[Core]\nDefaultISO = {iso}\n", encoding="utf-8"
            )
            inst = resolve_install(RunOptions(install_kind="brawlback", user_dir=port_user))
            self.assertEqual(inst.dolphin_exe.name, "Dolphin.exe")
            self.assertEqual(inst.launcher_dol.name, "Project+ Offline Launcher.dol")
            self.assertEqual(inst.brawl_iso.resolve(), iso.resolve())
            self.assertEqual(inst.sd_raw.name, "sd.raw")

    def test_run_lag_test_brawlback_missing_paths_aborts_before_usb(self):
        class NeverTouchUsbClient(MockAdapterClient):
            def connect(self) -> None:
                raise AssertionError("USB adapter must not be connected when Brawlback paths are missing!")

        with tempfile.TemporaryDirectory() as td:
            empty_user = Path(td) / "User"
            empty_user.mkdir()
            opts = RunOptions(
                install_kind="brawlback",
                dolphin_exe=Path("/nonexistent/Dolphin.exe"),
                launcher_dol=Path("/nonexistent/Project+ Offline Launcher.dol"),
                user_dir=empty_user,
                brawl_iso=Path("/nonexistent/brawl.iso"),
                sd_raw=Path("/nonexistent/sd.raw"),
                mock_adapter=False,
                skip_dolphin_launch=False,
            )
            with self.assertRaises(FileNotFoundError) as ctx:
                run_lag_test(opts, client=NeverTouchUsbClient(), log=lambda _: None)
            self.assertIn("Brawlback Client", str(ctx.exception))

    def test_run_lag_test_auto_switch_order_and_restore_on_error(self):
        class LifecycleClient(MockAdapterClient):
            def __init__(self, *, fail_on_launch: bool = False):
                super().__init__(mean_latency_ms=33.0, sample_count=40)
                self.events: list[str] = []
                self.fail_on_launch = fail_on_launch

            def ensure_lag_test_mode(self, *, log=None) -> ModeSwitchState:
                self.events.append("ensure")
                return ModeSwitchState(
                    initial_mode="switch_dolphin",
                    switched_from_game_to_config=True,
                    switched_from_config_to_lag_test=True,
                    restore_mode_index=0,
                    lag_test_mode_index=1,
                )

            def connect(self) -> None:
                self.events.append("connect")
                super().connect()

            def send_runtime_config(self, config) -> None:
                self.events.append("config")
                super().send_runtime_config(config)

            def launch_lag_test(self) -> None:
                self.events.append("launch")
                if self.fail_on_launch:
                    raise RuntimeError("simulated launch failure")
                super().launch_lag_test()

            def collect_capture(self):
                self.events.append("collect")
                return super().collect_capture()

            def close(self) -> None:
                self.events.append("close")
                super().close()

            def restore_mode(self, state: ModeSwitchState, *, log=None, reclaim_timeout_s=5.0) -> bool:
                self.events.append("restore")
                return getattr(self, "restore_return", True)

        with tempfile.TemporaryDirectory() as td:
            # 1. Normal auto-switch run collects capture BEFORE restoring adapter mode
            c1 = LifecycleClient()
            opts1 = RunOptions(
                output_dir=Path(td) / "out1",
                mock_adapter=False,
                skip_dolphin_launch=True,
                auto_switch_mode=True,
            )
            run_lag_test(opts1, client=c1, log=lambda _: None)
            self.assertEqual(
                c1.events,
                ["ensure", "connect", "config", "launch", "close", "connect", "collect", "close", "restore"],
            )

            # 2. Mid-run error STILL triggers restore_mode in finally
            c2 = LifecycleClient(fail_on_launch=True)
            opts2 = RunOptions(
                output_dir=Path(td) / "out2",
                mock_adapter=False,
                skip_dolphin_launch=True,
                auto_switch_mode=True,
            )
            with self.assertRaises(RuntimeError):
                run_lag_test(opts2, client=c2, log=lambda _: None)
            self.assertEqual(c2.events, ["ensure", "connect", "config", "launch", "close", "restore"])

            # 3. auto_switch_mode=False skips both ensure_lag_test_mode and restore_mode
            c3 = LifecycleClient()
            opts3 = RunOptions(
                output_dir=Path(td) / "out3",
                mock_adapter=False,
                skip_dolphin_launch=True,
                auto_switch_mode=False,
            )
            run_lag_test(opts3, client=c3, log=lambda _: None)
            self.assertNotIn("ensure", c3.events)
            self.assertNotIn("restore", c3.events)

            # 4. restore_mode returning False logs an explicit recovery warning (never silent)
            c4 = LifecycleClient()
            c4.restore_return = False  # type: ignore[attr-defined]
            logs4: list[str] = []
            run_lag_test(
                RunOptions(
                    output_dir=Path(td) / "out4",
                    mock_adapter=False,
                    skip_dolphin_launch=True,
                    auto_switch_mode=True,
                ),
                client=c4,
                log=logs4.append,
            )
            self.assertTrue(any("could not auto-restore" in line for line in logs4))
            self.assertTrue(any("Restore Switch/Dolphin Mode" in line for line in logs4))

            # 5. Legacy 7-method AdapterClient without mode-switch methods still works with auto_switch_mode=True
            backing = MockAdapterClient(mean_latency_ms=34.0, sample_count=30)

            class LegacySevenMethodClient:
                connect = backing.connect
                close = backing.close
                get_device_id = backing.get_device_id
                get_static_data = backing.get_static_data
                send_runtime_config = backing.send_runtime_config
                launch_lag_test = backing.launch_lag_test
                collect_capture = backing.collect_capture

            run_lag_test(
                RunOptions(
                    output_dir=Path(td) / "out5",
                    mock_adapter=False,
                    skip_dolphin_launch=True,
                    auto_switch_mode=True,
                ),
                client=LegacySevenMethodClient(),  # type: ignore[arg-type]
                log=lambda _: None,
            )

    def test_cli_restore_adapter_and_run_error_handling(self):
        from unittest.mock import patch
        from pplus_lag_test.cli import main as cli_main
        from pplus_lag_test.usb_protocol import AdapterProtocolError

        class FakeOkCliAdapter:
            def switch_to_dolphin_mode(self, *, log=None):
                return {"restored": True, "device_mode": "SWITCH_DOLPHIN", "message": "Restored ok."}

        class FakeErrCliAdapter:
            def switch_to_dolphin_mode(self, *, log=None):
                raise AdapterProtocolError("No adapter found")

        with patch("pplus_lag_test.cli.LibUsbAdapterClient", return_value=FakeOkCliAdapter()):
            self.assertEqual(cli_main(["restore-adapter"]), 0)

        with patch("pplus_lag_test.cli.LibUsbAdapterClient", return_value=FakeErrCliAdapter()):
            self.assertEqual(cli_main(["restore-adapter"]), 1)

        with patch("pplus_lag_test.cli.run_lag_test", side_effect=AdapterProtocolError("Adapter busy")) as m_run:
            rc = cli_main(["run", "--no-auto-switch"])
            self.assertEqual(rc, 1)
            called_opts = m_run.call_args.args[0]
            self.assertFalse(called_opts.auto_switch_mode)

    def test_empty_capture_logs_core_diagnosis_and_note(self):
        class EmptyCaptureClient(MockAdapterClient):
            def collect_capture(self) -> AdapterCapture:
                return AdapterCapture(
                    static_data=StaticLagTesterData(0x0207, 0x0308, 0x05020000),
                    dynamic_data=DynamicLagTesterData(1.0, 0, 1),
                    runs=[],
                    measures_by_run=[],
                    waveforms=[],
                    core0_logs=[
                        BinaryLogEntry(15, 11000, (), 11_000_000, "Lag test setup - first poll"),
                        BinaryLogEntry(18, 16000, (), 16_000_000, "Lag test setup - rumble received (boot ready)"),
                        BinaryLogEntry(19, 21500, (), 21_500_000, "Lag test setup - done (LED white, ready for button press)"),
                    ],
                    core1_logs=[BinaryLogEntry(20, 250, (), 250_000, "Core 1 init")],
                )

        with tempfile.TemporaryDirectory() as td:
            logs: list[str] = []
            report, jpath, hpath = run_lag_test(
                RunOptions(
                    output_dir=Path(td),
                    mock_adapter=False,
                    skip_dolphin_launch=True,
                    auto_switch_mode=False,
                ),
                client=EmptyCaptureClient(),
                log=logs.append,
            )
            self.assertTrue(jpath.is_file() and hpath.is_file())
            self.assertEqual(len(report.run_analyses), 0)
            self.assertTrue(any("0 runs recorded. Diagnosis:" in line for line in logs))
            self.assertTrue(any("Adapter Core 0 log:" in line for line in logs))
            self.assertTrue(any("button on the Lossless Adapter was not pressed" in n for n in report.notes))
            reloaded_cap, _ = load_capture_json(jpath)
            self.assertEqual(reloaded_cap.core0_logs[1].timestamp_us, 16_000_000)
            self.assertIn("rumble received", reloaded_cap.core0_logs[1].description)


if __name__ == "__main__":
    unittest.main()
