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
    compute_breakdown,
    linear_quantile,
    load_capture_json,
    render_html_report,
)
from pplus_lag_test.config_audit import parse_ini, parse_toml  # noqa: E402
from pplus_lag_test.payload import GCT_FOOTER, GCT_HEADER  # noqa: E402
from pplus_lag_test.runner import (  # noqa: E402
    RunOptions,
    prepare_isolated_emissary_dir,
    prepare_isolated_user_dir,
    run_lag_test,
)
from pplus_lag_test.usb_protocol import LagTestRunInfo, MockAdapterClient  # noqa: E402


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
        rows = build_brawl_online_projections(
            40.0, configured_input_delay=0, rollback_present_pacing=True
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].delay_frames, 0)
        # Low ping (40 ms) Normal Auto -> 1f; with Host Decode (-1f) == offline 40.0 ms
        self.assertEqual(rows[1].delay_frames, 1)
        self.assertAlmostEqual(rows[1].projected_no_host_decode_ms, 40.0 + FRAME_MS, places=2)
        self.assertAlmostEqual(rows[1].projected_with_host_decode_ms, 40.0, places=2)
        # Mid ping (90 ms) Normal Auto -> 2f; with Host Decode (-1f) == 40.0 + 1f
        self.assertEqual(rows[2].delay_frames, 2)
        self.assertAlmostEqual(rows[2].projected_with_host_decode_ms, 40.0 + FRAME_MS, places=2)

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

            # Core Dolphin.ini enables GC adapters + rumble and contains no user.json
            core_ini = parse_ini(Path(env["BRAWL_ONLINE_CORE"]) / "Config" / "Dolphin.ini")
            self.assertEqual(core_ini["Core"]["SIDevice0"], "12")
            self.assertEqual(core_ini["Core"]["AdapterRumble0"], "True")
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


if __name__ == "__main__":
    unittest.main()
