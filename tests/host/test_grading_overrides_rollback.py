from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.analysis import (
    BRAWL_NO_HOST_DECODE_ENGINE_FRAMES,
    BRAWL_OFFLINE_ENGINE_FRAMES,
    BRAWL_ONLINE_ENGINE_FRAMES,
    BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES,
    FRAME_MS,
    MELEE_CRT_REFERENCE_MS,
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    FullLagReport,
    RunAnalysis,
    SetupGrade,
    compute_breakdown,
    compute_diagnostics,
    compute_setup_grade,
    load_capture_json,
    render_html_report,
)
from pplus_lag_test.config_audit import parse_ini, parse_toml
from pplus_lag_test.gui import create_server
from pplus_lag_test.runner import (
    RunOptions,
    SettingOverrides,
    _LocalBrawlbackRendezvous,
    _copy_if_exists,
    build_brawlback_active_rollback_ticket,
    build_report_from_capture,
    prepare_isolated_emissary_dir,
    prepare_isolated_user_dir,
    run_lag_test,
)


def _make_analysis(
    avg80_ms: float,
    *,
    polling_rate_hz: float = 995.0,
    nb_measures: int = 120,
    q10_ms: float | None = None,
    q90_ms: float | None = None,
    avg10_ms: float | None = None,
    avg60_ms: float | None = None,
    avg90_ms: float | None = None,
    resp_0_80_ms: float = 3.0,
) -> RunAnalysis:
    q10 = (avg80_ms - 8.5) if q10_ms is None else q10_ms
    q90 = (avg80_ms + 8.5) if q90_ms is None else q90_ms
    a10 = (avg80_ms - 3.0) if avg10_ms is None else avg10_ms
    a60 = (avg80_ms - 1.0) if avg60_ms is None else avg60_ms
    a90 = (avg80_ms + 0.8) if avg90_ms is None else avg90_ms
    return RunAnalysis(
        nb_measures=nb_measures,
        outliers_excluded=0,
        polling_rate_hz=polling_rate_hz,
        black_to_white=True,
        remanence_measured=True,
        added_delay_frames=0,
        average10_ms=a10,
        average60_ms=a60,
        average80_ms=avg80_ms,
        average90_ms=a90,
        quantile01_ms=q10 - 2.0,
        quantile1_ms=q10 - 1.0,
        quantile10_ms=q10,
        median_ms=avg80_ms,
        quantile90_ms=q90,
        quantile99_ms=q90 + 1.0,
        quantile999_ms=q90 + 2.0,
        response_0_80_ms=resp_0_80_ms,
        min_ms=q10 - 3.0,
        max_ms=q90 + 3.0,
    )


class SetupGradeAndDiagnosticsTests(unittest.TestCase):
    def test_all_fourteen_grade_bands_on_melee_crt(self) -> None:
        cases = [
            (10.5, "X"),
            (14.8, "SSS"),
            (17.5, "SS"),
            (19.6, "S+"),
            (23.6, "S"),
            (25.5, "A+"),
            (28.0, "A"),
            (31.0, "B+"),
            (34.0, "B"),
            (37.5, "B-"),
            (42.0, "C+"),
            (48.0, "C"),
            (54.0, "C-"),
            (58.0, "F"),
        ]
        for ms, expected in cases:
            g = compute_setup_grade(_make_analysis(ms), crt_reference_ms=MELEE_CRT_REFERENCE_MS)
            self.assertIsNotNone(g)
            assert g is not None
            self.assertEqual(g.grade, expected, f"Expected {expected} for {ms} ms, got {g.grade}")

    def test_pplus_crt_shift_and_host_decode_active_rollback_normalization(self) -> None:
        # Offline P+ 3.2.1 on Brawl Online 0.2.35+ (0xFFE0 Frame-End Present, OfflineInputDelay=0):
        # 1 host engine frame (16.683 ms gfPadReadThread).
        # 39.98 ms total (23.3 ms system 0f + 16.68 ms 1f) -> base_0f_ms = 23.3 ms -> Grade S.
        # Online with GC Host Decode has 0 extra engine frames (base_0f + D*f), so analog CRT
        # delay = (67.2 - 23.3) / 16.683 = 2.63f -> recommended 3f!
        g_pplus = compute_setup_grade(
            _make_analysis(23.3 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            vsync_enabled=False,
            install_kind="brawl_online",
        )
        assert g_pplus is not None
        self.assertEqual(g_pplus.grade, "S")
        self.assertAlmostEqual(g_pplus.base_0f_ms, 23.3, places=2)
        self.assertAlmostEqual(g_pplus.engine_pipeline_ms, 1.0 * FRAME_MS, places=2)
        self.assertEqual(g_pplus.recommended_crt_delay_frames, 3)
        self.assertIn("If online delay were analog", g_pplus.analog_crt_summary)

        # Brawlback (whole-machine rollback, no Host Decode / 0xFFE0): online retains 1f engine
        # pipeline -> analog CRT delay = (67.2 - 39.98) / 16.683 = 1.63f -> recommended 2f.
        g_bb = compute_setup_grade(
            _make_analysis(23.3 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            vsync_enabled=False,
            install_kind="brawlback",
        )
        assert g_bb is not None
        self.assertEqual(g_bb.grade, "S")
        self.assertEqual(g_bb.recommended_crt_delay_frames, 2)

        # Breakdown isolates 1f Brawl engine pipeline cleanly from unattributed PC/monitor lag
        bd_pplus = compute_breakdown(
            _make_analysis(23.3 + 1.0 * FRAME_MS),
            refresh_hz=165.0,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
        )
        self.assertEqual(bd_pplus.engine_pipeline_frames, 1)
        self.assertAlmostEqual(bd_pplus.engine_pipeline_ms, 1.0 * FRAME_MS, places=2)
        bd_0f = compute_breakdown(_make_analysis(23.3), refresh_hz=165.0, engine_pipeline_frames=0)
        self.assertAlmostEqual(bd_pplus.unattributed_system_ms, bd_0f.unattributed_system_ms, places=2)

        # Fast 360 Hz OLED P+ setup (14.5 ms system 0f + 1f offline = 31.18 ms):
        # Grade SSS and deoptimize_to_crt at Brawl Online 2f delay (47.87 ms vs 67.2 ms CRT = -19.33 ms)
        g_fast = compute_setup_grade(
            _make_analysis(14.5 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            vsync_enabled=False,
            install_kind="brawl_online",
        )
        assert g_fast is not None
        self.assertEqual(g_fast.grade, "SSS")
        self.assertEqual(g_fast.tuning_direction, "deoptimize_to_crt")

        g_ultra = compute_setup_grade(
            _make_analysis(13.5 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            vsync_enabled=False,
            install_kind="brawl_online",
        )
        assert g_ultra is not None
        self.assertEqual(g_ultra.grade, "SSS")
        self.assertEqual(g_ultra.tuning_direction, "deoptimize_to_crt")
        self.assertTrue(any("VSync ON" in t for t in g_ultra.tuning_tips))

        # 0f Melee / LAM2 compatibility: 23.3 ms vs 58.2 ms Melee CRT -> Grade S, 2f at_crt_parity
        g_melee = compute_setup_grade(
            _make_analysis(23.3),
            crt_reference_ms=MELEE_CRT_REFERENCE_MS,
            engine_pipeline_frames=0,
            vsync_enabled=False,
        )
        assert g_melee is not None
        self.assertEqual(g_melee.grade, "S")
        self.assertEqual(g_melee.recommended_crt_delay_frames, 2)
        self.assertEqual(g_melee.tuning_direction, "at_crt_parity")

        # Active Rollback on Brawl Online 0.2.35+ (2f delay + host_decode_active=True -> 0f engine + 2f delay):
        # 50.0 ms measured - 2f (33.37 ms) = 16.63 ms 0f base -> SS (NOT false X!)
        g_bo_rb = compute_setup_grade(
            _make_analysis(50.0),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            measured_delay_frames=2,
            host_decode_active=True,
            is_active_rollback=True,
            engine_pipeline_frames=BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES,
            install_kind="brawl_online",
        )
        assert g_bo_rb is not None
        self.assertEqual(g_bo_rb.grade, "SS")
        self.assertAlmostEqual(g_bo_rb.base_0f_ms, 50.0 - 2.0 * FRAME_MS, places=2)
        self.assertEqual(g_bo_rb.recommended_crt_delay_frames, 3)

        # Active Rollback on Brawl Online WITHOUT Host Decode at delay=0f (real Wii Remote):
        # is_active_rollback=True + host_decode_active=False -> online_base_engine_f=1 -> proj == measured!
        g_bo_wii0 = compute_setup_grade(
            _make_analysis(40.0),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            measured_delay_frames=0,
            configured_online_delay_frames=0,
            host_decode_active=False,
            is_active_rollback=True,
            engine_pipeline_frames=BRAWL_NO_HOST_DECODE_ENGINE_FRAMES,
            install_kind="brawl_online",
        )
        assert g_bo_wii0 is not None
        self.assertAlmostEqual(g_bo_wii0.base_0f_ms, 40.0 - FRAME_MS, places=2)
        self.assertAlmostEqual(g_bo_wii0.projected_at_configured_delay_ms, 40.0, places=2)

        # High-latency setup triggers optimize_lower tips and preserves signed negative analog CRT delay
        g_slow = compute_setup_grade(
            _make_analysis(45.0 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            vsync_enabled=True,
            gfx_backend="OGL",
            audio_backend="Cubeb",
            borderless_or_windowed=True,
            refresh_hz=60.0,
            install_kind="brawl_online",
        )
        assert g_slow is not None
        self.assertEqual(g_slow.grade, "C")
        self.assertEqual(g_slow.tuning_direction, "optimize_lower")
        self.assertGreater(g_slow.analog_crt_delay_frames, 0.0)
        joined = " ".join(g_slow.tuning_tips)
        self.assertIn("Disable VSync", joined)
        self.assertIn("Exclusive Fullscreen", joined)
        self.assertIn("Vulkan", joined)
        self.assertIn("WASAPI", joined)

        # Slower than CRT even at 0f online -> signed negative analog_crt_delay_frames preserved
        g_very_slow = compute_setup_grade(
            _make_analysis(90.0),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            install_kind="brawl_online",
        )
        assert g_very_slow is not None
        self.assertLess(g_very_slow.analog_crt_delay_frames, 0.0)
        self.assertEqual(g_very_slow.recommended_crt_delay_frames, 0)

        # Custom CRT ref (85 ms) only changes delay recommendations, never shifts absolute grade
        g_custom = compute_setup_grade(
            _make_analysis(23.5 + 1.0 * FRAME_MS),
            crt_reference_ms=85.0,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            install_kind="brawl_online",
        )
        assert g_custom is not None
        self.assertEqual(g_custom.grade, "S")
        self.assertEqual(g_custom.recommended_crt_delay_frames, 4)

        # EmissaryRecomp "Vulkan (Auto)" must NOT trigger "test Vulkan" tip
        g_em = compute_setup_grade(
            _make_analysis(45.0 + 1.0 * FRAME_MS),
            crt_reference_ms=PPLUS_CRT_REFERENCE_ESTIMATE_MS,
            engine_pipeline_frames=BRAWL_OFFLINE_ENGINE_FRAMES,
            gfx_backend="Vulkan (Auto)",
            install_kind="emissary_recomp",
        )
        assert g_em is not None
        self.assertFalse(any("test Vulkan" in t for t in g_em.tuning_tips))

        # Non-finite CRT reference returns None cleanly
        self.assertIsNone(compute_setup_grade(_make_analysis(35.0), crt_reference_ms=float("inf")))

    def test_polling_rate_tiers_dyac_and_spread_diagnostics(self) -> None:
        # 500 Hz Ryzen quirk
        a500 = _make_analysis(35.0, polling_rate_hz=498.5)
        d500 = compute_diagnostics(a500, compute_breakdown(a500, refresh_hz=144))
        self.assertTrue(any("500 Hz" in d["title"] and "Ryzen" in d["detail"] for d in d500))

        # 250 Hz HIDUSBF quirk
        a250 = _make_analysis(35.0, polling_rate_hz=250.0)
        d250 = compute_diagnostics(a250, compute_breakdown(a250, refresh_hz=144))
        self.assertTrue(any("250 Hz" in d["title"] and "HIDUSBF" in d["detail"] for d in d250))

        # Healthy 1000 Hz + slow 60->80% DyAc stepped curve + wide spread
        a_dyac = _make_analysis(
            35.0,
            polling_rate_hz=996.0,
            avg10_ms=28.0,
            avg60_ms=29.0,
            avg90_ms=36.0,
            q10_ms=20.0,
            q90_ms=52.0,
        )
        d_dyac = compute_diagnostics(a_dyac, compute_breakdown(a_dyac, refresh_hz=144))
        self.assertTrue(any("healthy" in d["title"].lower() for d in d_dyac))
        self.assertTrue(any("DyAc" in d["detail"] for d in d_dyac))
        self.assertTrue(any("Wide 10%-90%" in d["title"] for d in d_dyac))

    def test_html_report_sanitizes_grade_color_and_renders_metadata(self) -> None:
        a = _make_analysis(35.0)
        bd = compute_breakdown(a, refresh_hz=144, measured_active_delay_frames=2)
        bad_grade = SetupGrade(
            grade="S+",
            color="red;background:url(x)",  # hostile color value must fall back to #22d3ee
            summary="Test grade",
            measured_avg80_ms=35.0,
            base_0f_ms=35.0,
            grade_score_ms=18.3,
            crt_reference_ms=74.9,
            measured_delay_frames=0,
            host_decode_active=False,
            recommended_crt_delay_frames=2,
            projected_at_recommended_delay_ms=68.4,
            delta_at_recommended_delay_ms=-6.5,
            delta_at_2f_ms=-6.5,
            tuning_direction="deoptimize_to_crt",
            tuning_tips=["Try VSync On."],
        )
        rep = FullLagReport(
            tool_version="0.2.0",
            target_emulator="Brawl Online Dolphin",
            crt_reference_ms=74.9,
            crt_reference_label="Est. P+ Wii + CRT",
            primary_run_index=0,
            run_analyses=[a],
            breakdown=bd,
            online_projections=[],
            audit=None,
            setup_grade=bad_grade,
            overrides_applied={"vsync": True, "gfx_backend": "Vulkan"},
            rollback_session={
                "mode": "active_rollback",
                "engine_label": "Brawl Online Gprb::Session",
                "delay_frames": 2,
                "verified_running": True,
            },
        )
        html_out = render_html_report(rep)
        self.assertNotIn("url(x)", html_out)
        self.assertIn("#22d3ee", html_out)
        self.assertIn("ACTIVE ROLLBACK:", html_out)
        self.assertIn("PER-RUN OVERRIDES:", html_out)
        self.assertIn("Active Rollback / Added Input Delay", html_out)


class OverridesAndRollbackTests(unittest.TestCase):
    def test_setting_overrides_validation_and_dolphin_isolation(self) -> None:
        ov = SettingOverrides.from_dict(
            {
                "gfx_backend": "d3d12",
                "display_mode": "borderless",
                "vsync": True,
                "internal_resolution": 3,
                "immediate_xfb": False,
                "early_xfb": False,
                "rush_frame_presentation": False,
                "smooth_early_presentation": True,
                "rollback_present_pacing": False,
                "audio_backend": "wasapi",
            },
            install_kind="brawl_online",
        )
        self.assertEqual(ov.gfx_backend, "D3D12")
        self.assertEqual(ov.audio_backend, "WASAPI")

        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"gfx_backend": "BadAPI"}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"gfx_backend": "Null"}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"internal_resolution": True}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"internal_resolution": 2.9}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"unknown_knob": 1}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"msaa": 4}, install_kind="brawl_online")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"audio_backend": "WASAPI"}, install_kind="emissary_recomp")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"rollback_present_pacing": False}, install_kind="brawlback")
        with self.assertRaises(ValueError):
            SettingOverrides.from_dict({"msaa": 3}, install_kind="emissary_recomp")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_u = root / "SrcUser"
            (src_u / "Config").mkdir(parents=True)
            (src_u / "Config" / "Dolphin.ini").write_text(
                "[Core]\nGFXBackend = Vulkan\nRollbackPresentPacing = True\n[Display]\nRenderToMain = True\n[DSP]\nBackend = Cubeb\n",
                encoding="utf-8",
            )
            (src_u / "Config" / "GFX.ini").write_text(
                "[Hardware]\nVSync = False\n[Hacks]\nImmediateXFBEnable = True\n",
                encoding="utf-8",
            )
            dol = root / "Project+ Offline Launcher.dol"
            iso = root / "brawl.iso"
            sd = root / "sd.raw"
            dol.write_bytes(b"DOL")
            iso.write_bytes(b"ISO")
            sd.write_bytes(b"SD")

            dst_u = root / "TmpUser"
            prepare_isolated_user_dir(
                src_u,
                dst_u,
                launcher_dol=dol,
                brawl_iso=iso,
                sd_raw=sd,
                overrides=ov,
            )

            # Verify temp config has every override including RenderToMain = False
            d_ini = parse_ini(dst_u / "Config" / "Dolphin.ini")
            g_ini = parse_ini(dst_u / "Config" / "GFX.ini")
            self.assertEqual(d_ini["Core"]["GFXBackend"], "D3D12")
            self.assertEqual(d_ini["Display"]["Fullscreen"], "True")
            self.assertEqual(d_ini["Display"]["RenderToMain"], "False")
            self.assertEqual(d_ini["Core"]["RollbackPresentPacing"], "False")
            self.assertEqual(d_ini["Core"]["RushFramePresentation"], "False")
            self.assertEqual(d_ini["Core"]["SmoothEarlyPresentation"], "True")
            self.assertEqual(d_ini["DSP"]["Backend"], "WASAPI")
            self.assertEqual(g_ini["Settings"]["BorderlessFullscreen"], "True")
            self.assertEqual(g_ini["Settings"]["InternalResolution"], "3")
            self.assertEqual(g_ini["Hardware"]["VSync"], "True")
            self.assertEqual(g_ini["Hacks"]["ImmediateXFBEnable"], "False")
            self.assertEqual(g_ini["Hacks"]["EarlyXFBOutput"], "False")

            # Verify original saved user config was NOT modified
            orig_d = parse_ini(src_u / "Config" / "Dolphin.ini")
            orig_g = parse_ini(src_u / "Config" / "GFX.ini")
            self.assertEqual(orig_d["Core"]["GFXBackend"], "Vulkan")
            self.assertEqual(orig_d["DSP"]["Backend"], "Cubeb")
            self.assertEqual(orig_g["Hardware"]["VSync"], "False")

    def test_emissary_overrides_isolated_in_config_toml(self) -> None:
        ov = SettingOverrides.from_dict(
            {
                "gfx_backend": "d3d12",
                "display_mode": "windowed",
                "vsync_mode": "off",
                "frame_interpolation_fps": 0,
                "frame_interpolation_mode": "predict",
                "resolution_multiplier": 1.5,
                "msaa": 2,
            },
            install_kind="emissary_recomp",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / "prog" / "WiiCompiled.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")
            src_ud = root / "UserData"
            (src_ud / "Codes").mkdir(parents=True)
            (src_ud / "Codes" / "RSBE01.gct").write_bytes(
                bytes.fromhex("00D0C0DE00D0C0DEF000000000000000")
            )
            orig_toml = (
                '[video]\ndisplay_mode = "exclusive"\nframe_interpolation_fps = 180\nmsaa = 4\n'
            )
            (src_ud / "Config.toml").write_text(orig_toml, encoding="utf-8")
            game_iso = root / "brawl.iso"
            sd = root / "sd.raw"
            game_iso.write_bytes(b"ISO")
            sd.write_bytes(b"SD")

            _, recomp_dir, _ = prepare_isolated_emissary_dir(
                exe,
                src_ud,
                root / "tmp",
                emissary_game_dir=game_iso,
                sd_raw=sd,
                overrides=ov,
            )
            raw_toml = (recomp_dir / "UserData" / "Config.toml").read_text(encoding="utf-8")
            parsed = parse_toml(recomp_dir / "UserData" / "Config.toml")
            vid = parsed["video"]
            self.assertEqual(vid["graphics_api"], "d3d12")
            self.assertEqual(vid["display_mode"], "windowed")
            self.assertEqual(vid["vsync"], False)
            self.assertEqual(vid["frame_interpolation_fps"], 0)
            self.assertEqual(vid["frame_interpolation_mode"], "predict")
            self.assertEqual(vid["resolution_multiplier"], 1.5)
            self.assertEqual(vid["msaa"], 2)
            # Whole-number resolution_multiplier (e.g. 2.0) must emit a TOML float literal ("2.0", not "2")
            ov_whole = SettingOverrides.from_dict({"resolution_multiplier": 2.0}, install_kind="emissary_recomp")
            _, recomp_dir2, _ = prepare_isolated_emissary_dir(
                exe, src_ud, root / "tmp2", emissary_game_dir=game_iso, sd_raw=sd, overrides=ov_whole
            )
            self.assertIn("resolution_multiplier = 2.0", (recomp_dir2 / "UserData" / "Config.toml").read_text(encoding="utf-8"))
            # Original untouched
            self.assertEqual((src_ud / "Config.toml").read_text(encoding="utf-8"), orig_toml)

    def test_copy_if_exists_tolerates_locked_cache_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "Cache"
            dst = root / "DstCache"
            src.mkdir()
            (src / "good.bin").write_bytes(b"ok")
            (src / "locked.cache").write_bytes(b"lock")

            real_copy2 = __import__("shutil").copy2

            def flaky_copy2(s, d, *a, **kw):
                if Path(s).name == "locked.cache":
                    raise PermissionError("file locked by open Dolphin")
                return real_copy2(s, d, *a, **kw)

            with mock.patch("pplus_lag_test.runner.shutil.copy2", side_effect=flaky_copy2):
                _copy_if_exists(src, dst, ignore_errors=True)
            self.assertTrue((dst / "good.bin").is_file())
            self.assertFalse((dst / "locked.cache").exists())

    def test_local_brawlback_rendezvous_and_ticket(self) -> None:
        rv = _LocalBrawlbackRendezvous()
        port = rv.start()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as cli:
                cli.settimeout(2.0)
                req = {"type": "register", "match_id": "m-123", "player_id": "player-one"}
                cli.sendto(json.dumps(req).encode("utf-8"), ("127.0.0.1", port))
                data, _ = cli.recvfrom(4096)
                reply = json.loads(data.decode("utf-8"))
                self.assertEqual(reply["type"], "manifest")
                self.assertEqual(reply["match_id"], "m-123")
                self.assertEqual(len(reply["players"]), 1)
                self.assertEqual(reply["players"][0]["seat"], 1)
                self.assertEqual(rv.registered_count, 1)
        finally:
            rv.stop()

        ticket = build_brawlback_active_rollback_ticket(
            rendezvous_port=port,
            brawl_iso=Path("brawl.iso"),
            sd_raw=Path("sd.raw"),
            status_path=Path("status.json"),
            delay_frames=3,
            rollback_window=6,
            stress_test=True,
            video_backend="Null",  # must normalize to valid Vulkan
            internal_resolution=0,  # 0 (Auto) must clamp to valid 1..12 schema value
            start_fullscreen=True,
        )
        self.assertEqual(ticket["mode"], "netplay")
        self.assertTrue(ticket["test_solo"])
        self.assertEqual(ticket["input_delay_override"], 3)
        self.assertEqual(ticket["rollback_window_override"], 6)
        self.assertEqual(ticket["video_backend"], "Vulkan")
        self.assertGreaterEqual(ticket["internal_resolution"], 1)
        self.assertEqual(ticket["frame_boundary"], 1)
        self.assertTrue(ticket["stress_test"])
        self.assertEqual(ticket["players"][0]["controller_tag"], "")
        self.assertEqual(ticket["players"][0]["controller_profile"], "")

    def test_active_rollback_roundtrip_delay0_unverified_and_autoboot_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            # Reject Emissary active rollback
            with self.assertRaises(ValueError):
                run_lag_test(
                    RunOptions(
                        install_kind="emissary_recomp",
                        rollback_mode="active_rollback",
                        mock_adapter=True,
                        output_dir=out,
                    ),
                    log=lambda _: None,
                )
            # Reject Brawl Online active rollback with auto_boot=False (P2 would deadlock in menus)
            with self.assertRaises(ValueError):
                run_lag_test(
                    RunOptions(
                        install_kind="brawl_online",
                        rollback_mode="active_rollback",
                        auto_boot=False,
                        mock_adapter=True,
                        output_dir=out,
                    ),
                    log=lambda _: None,
                )

            # Brawl Online active rollback (2f) mock preview must roundtrip identically through saved JSON
            rep, j_path, h_path = run_lag_test(
                RunOptions(
                    install_kind="brawl_online",
                    rollback_mode="active_rollback",
                    rollback_delay_frames=2,
                    overrides=SettingOverrides(vsync=True, rollback_present_pacing=False),
                    mock_adapter=True,
                    output_dir=out,
                ),
                log=lambda _: None,
            )
            assert rep.setup_grade is not None and rep.rollback_session is not None
            self.assertNotEqual(rep.setup_grade.grade, "X")
            self.assertEqual(rep.overrides_applied, {"vsync": True, "rollback_present_pacing": False})
            self.assertTrue(j_path.is_file() and h_path.is_file())

            cap2, meta2 = load_capture_json(j_path)
            raw2 = meta2["raw"]
            rep_rt = build_report_from_capture(
                cap2,
                None,
                target_emulator=raw2["target_emulator"],
                install_kind="brawl_online",
                crt_reference_ms=raw2["crt_reference_ms"],
                overrides_applied=raw2["overrides_applied"],
                rollback_session=raw2["rollback_session"],
            )
            assert rep_rt.setup_grade is not None
            self.assertAlmostEqual(
                rep_rt.run_analyses[0].average80_ms, rep.run_analyses[0].average80_ms, places=2
            )
            self.assertEqual(rep_rt.setup_grade.grade, rep.setup_grade.grade)

            # Brawl Online delay=0 active rollback mock preview shifts down -1f (host_decode_active) cleanly
            # and must yield the EXACT same base_0f_ms, Grade, AND offline projection row as 2f & offline!
            rep_off, _, _ = run_lag_test(
                RunOptions(
                    install_kind="brawl_online",
                    rollback_mode="offline",
                    mock_adapter=True,
                    output_dir=out,
                ),
                log=lambda _: None,
            )
            rep_d0, _, _ = run_lag_test(
                RunOptions(
                    install_kind="brawl_online",
                    rollback_mode="active_rollback",
                    rollback_delay_frames=0,
                    mock_adapter=True,
                    output_dir=out,
                ),
                log=lambda _: None,
            )
            assert rep_off.setup_grade is not None and rep_d0.setup_grade is not None
            self.assertEqual(rep_d0.setup_grade.grade, rep.setup_grade.grade)
            self.assertEqual(rep_off.setup_grade.grade, rep.setup_grade.grade)
            self.assertAlmostEqual(rep_d0.setup_grade.base_0f_ms, rep_off.setup_grade.base_0f_ms, delta=0.15)
            self.assertAlmostEqual(rep.setup_grade.base_0f_ms, rep_off.setup_grade.base_0f_ms, delta=0.15)
            self.assertAlmostEqual(
                rep_d0.online_projections[0].projected_with_host_decode_ms,
                rep_off.online_projections[0].projected_with_host_decode_ms,
                delta=0.15,
            )
            self.assertAlmostEqual(
                rep.online_projections[0].projected_with_host_decode_ms,
                rep_off.online_projections[0].projected_with_host_decode_ms,
                delta=0.15,
            )

            # Re-importing a pre-0.2.35 saved JSON (which stored breakdown.engine_pipeline_frames=1 on
            # Active Rollback with host_decode_active=True) or legacy JSON without engine_pipeline_frames
            # must re-derive eff_engine_frames consistently so setup_grade and online_projections agree!
            from pplus_lag_test.gui import GuiAppState

            legacy_obj = json.loads(j_path.read_text(encoding="utf-8"))
            legacy_obj["breakdown"]["engine_pipeline_frames"] = 1
            gui_state = GuiAppState(output_dir=out)
            rep_imp, _ = gui_state.import_capture_text(json.dumps(legacy_obj), source_name="legacy_rb.json")
            assert rep_imp.setup_grade is not None and rep_imp.breakdown is not None
            self.assertEqual(rep_imp.breakdown.engine_pipeline_frames, 0)
            self.assertEqual(rep_imp.setup_grade.grade, rep.setup_grade.grade)
            self.assertAlmostEqual(
                rep_imp.setup_grade.projected_at_configured_delay_ms,
                rep_imp.run_analyses[0].average80_ms,
                delta=0.15,
            )

            # Unverified rollback_session (verified_running=False, mock_preview=False) must NOT subtract delay
            rep_unv = build_report_from_capture(
                cap2,
                None,
                target_emulator="Brawl Online Dolphin",
                install_kind="brawl_online",
                rollback_session={
                    "mode": "active_rollback",
                    "engine": "brawl_online_gprb",
                    "delay_frames": "invalid_str",
                    "host_decode_active": True,
                    "verified_running": False,
                    "mock_preview": False,
                },
            )
            assert rep_unv.setup_grade is not None
            self.assertEqual(rep_unv.setup_grade.measured_delay_frames, 0)
            self.assertTrue(any("not verified running" in d["title"] for d in rep_unv.diagnostics))
            self.assertIn("Unverified", render_html_report(rep_unv))


class GuiOverridesAndRollbackApiTests(unittest.TestCase):
    def test_gui_api_validates_overrides_and_rollback_and_lists_grade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            server, state, url = create_server(port=0, output_dir=Path(td))
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            th.start()
            try:
                def post(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        url.rstrip("/") + path,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-CSRF-Token": state.csrf_token,
                        },
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # Reject active_rollback on emissary_recomp
                code, body = post(
                    "/api/run",
                    {"kind": "emissary_recomp", "rollback_mode": "active_rollback", "mock": True},
                )
                self.assertEqual(code, 400)
                self.assertIn("Brawl Online", body["error"])

                # Reject invalid override and float-for-int delay
                code, _ = post(
                    "/api/run",
                    {"kind": "brawl_online", "overrides": {"gfx_backend": "Bogus"}, "mock": True},
                )
                self.assertEqual(code, 400)
                code, _ = post(
                    "/api/run",
                    {"kind": "brawl_online", "rollback_mode": "active_rollback", "rollback_delay_frames": 2.9, "mock": True},
                )
                self.assertEqual(code, 400)
                code, _ = post(
                    "/api/run",
                    {"kind": "brawl_online", "rollback_mode": "active_rollback", "auto_boot": False, "mock": True},
                )
                self.assertEqual(code, 400)

                # A stray JSON with NaN in output_dir must be safely skipped by /api/runs
                (Path(td) / "corrupt-nan.json").write_text(
                    '{"run_analyses": [], "overrides_applied": {"bad": NaN}}',
                    encoding="utf-8",
                )

                # Accept valid active_rollback + overrides mock run
                code, _ = post(
                    "/api/run",
                    {
                        "kind": "brawlback",
                        "rollback_mode": "active_rollback",
                        "rollback_delay_frames": 2,
                        "rollback_window": 5,
                        "overrides": {"gfx_backend": "Vulkan", "vsync": True},
                        "mock": True,
                    },
                )
                self.assertEqual(code, 202)
                for _ in range(40):
                    with urllib.request.urlopen(url.rstrip("/") + "/api/job", timeout=5) as r:
                        j = json.loads(r.read().decode("utf-8"))
                    if j["status"] in ("done", "error"):
                        break
                    time.sleep(0.1)
                self.assertEqual(j["status"], "done", j)

                with urllib.request.urlopen(url.rstrip("/") + "/api/runs", timeout=5) as r:
                    runs = json.loads(r.read().decode("utf-8"))["runs"]
                self.assertEqual(len(runs), 1)
                self.assertTrue(runs[0]["grade"])
                self.assertEqual(runs[0]["rollback_mode"], "active_rollback")
                self.assertEqual(runs[0]["rollback_delay_frames"], 2)
                self.assertEqual(runs[0]["overrides_applied"]["vsync"], True)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
