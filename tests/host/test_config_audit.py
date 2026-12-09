"""Host unit tests for Brawl Online, Brawlback, EmissaryRecomp, and Project+ Dolphin setup auditing."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.config_audit import (  # noqa: E402
    _CONFLICTING_ADAPTER_PROCESSES,
    DELAY_FIXED_ZERO,
    DELAY_PROFILE_AGGRESSIVE,
    DELAY_PROFILE_NORMAL,
    DELAY_PROFILE_SMOOTH,
    AuditReport,
    MonitorInfo,
    audit_dolphin_setup,
    audit_emissary_setup,
    brawl_online_delay_for_ping,
    brawl_online_delay_label,
    brawl_online_offline_delay_frames,
    brawl_online_profile_delay_from_game_rtt,
    brawlback_latency_label,
    detect_brawl_online_install,
    detect_brawlback_install,
    detect_emissary_recomp_install,
    parse_toml,
    read_brawlback_client_settings,
)


class ConfigAuditTests(unittest.TestCase):
    def test_brawl_online_delay_thresholds(self):
        # Exact GameplaySession.h static_assert points for ProfileInputDelay(level, game_rtt_ms)
        for rtt, expected in ((80, 1), (120, 2), (150, 3), (200, 4), (250, 4), (300, 6)):
            self.assertEqual(brawl_online_profile_delay_from_game_rtt(DELAY_PROFILE_NORMAL, rtt), expected)
        for rtt, expected in ((80, 1), (150, 1), (151, 2), (184, 3), (250, 4), (251, 5)):
            self.assertEqual(brawl_online_profile_delay_from_game_rtt(DELAY_PROFILE_AGGRESSIVE, rtt), expected)
        for rtt, expected in ((30, 1), (60, 2), (100, 3), (150, 4), (184, 4), (300, 7)):
            self.assertEqual(brawl_online_profile_delay_from_game_rtt(DELAY_PROFILE_SMOOTH, rtt), expected)
        self.assertEqual(brawl_online_profile_delay_from_game_rtt(DELAY_PROFILE_AGGRESSIVE, -1), 2)
        self.assertEqual(brawl_online_profile_delay_from_game_rtt(DELAY_PROFILE_SMOOTH, -1), 2)

        # Control RTT -> GameRoundTrip = ping + 16.683 ms; engine_profile_frames=0 vs +1 (Frame-End Present)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 20.0, engine_profile_frames=0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 73.0, engine_profile_frames=0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 74.0, engine_profile_frames=0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 123.0, engine_profile_frames=0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 124.0, engine_profile_frames=0), 3)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 173.0, engine_profile_frames=0), 3)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 174.0, engine_profile_frames=0), 4)

        # Default engine_profile_frames=1 adds +1f on Automatic profiles (0.2.35+ Frame-End Present)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 40.0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 90.0), 3)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 140.0), 4)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_AGGRESSIVE, 90.0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_SMOOTH, 40.0), 3)

        # Fixed overrides are NEVER modified by engine_profile_frames; bool/out-of-range normalize to Auto Normal
        self.assertEqual(brawl_online_delay_for_ping(DELAY_FIXED_ZERO, 150.0, engine_profile_frames=1), 0)
        self.assertEqual(brawl_online_delay_for_ping(2, 10.0, engine_profile_frames=1), 2)
        self.assertEqual(brawl_online_delay_for_ping(12, 40.0, engine_profile_frames=1), 2)
        self.assertEqual(brawl_online_delay_for_ping(-4, 90.0, engine_profile_frames=1), 3)
        self.assertEqual(brawl_online_delay_for_ping(True, 40.0, engine_profile_frames=1), 2)  # type: ignore[arg-type]
        self.assertEqual(brawl_online_delay_label(0), "Auto (Normal)")
        self.assertEqual(brawl_online_delay_label(-3), "Fixed 0 frames")

        # OfflineInputDelay formula (launcher/src/common/input_delay.ts)
        self.assertEqual(brawl_online_offline_delay_frames(2, True), 1)
        self.assertEqual(brawl_online_offline_delay_frames(3, True), 2)
        self.assertEqual(brawl_online_offline_delay_frames(1, True), 0)
        self.assertEqual(brawl_online_offline_delay_frames(DELAY_FIXED_ZERO, True), 0)
        self.assertEqual(brawl_online_offline_delay_frames(DELAY_PROFILE_NORMAL, True), 0)
        self.assertEqual(brawl_online_offline_delay_frames(DELAY_PROFILE_SMOOTH, True), 1)
        self.assertEqual(brawl_online_offline_delay_frames(DELAY_PROFILE_NORMAL, True, 3), 2)
        self.assertEqual(brawl_online_offline_delay_frames(2, False), 0)
        self.assertEqual(brawl_online_offline_delay_frames(True, True), 0)  # type: ignore[arg-type]

    def test_brawl_online_0236_offline_delay_borderless_default_pponline_sd_and_wiicompiled(self):
        # EmissaryRecomp's real executable name (WiiCompiled.exe) must be checked for USB conflicts
        self.assertTrue(any(needle == "wiicompiled" for needle, _ in _CONFLICTING_ADAPTER_PROCESSES))

        with tempfile.TemporaryDirectory() as td:
            bo = Path(td)
            netplay = bo / "netplay"
            user = netplay / "User"
            (user / "Config").mkdir(parents=True)
            (user / "Launcher").mkdir(parents=True)
            (netplay / "pponline-sd").mkdir(parents=True)
            (netplay / "Dolphin.exe").write_bytes(b"exe")
            (user / "Launcher" / "Project+ Offline Launcher.dol").write_bytes(b"dol")
            # No User/Wii/sd.raw -> must fall back to netplay/pponline-sd/sd.raw
            (netplay / "pponline-sd" / "sd.raw").write_bytes(b"sd")
            (bo / "Settings").write_text(
                '{"lastRunVersion": "0.2.36", "settings": {"inputDelay": 2}}',
                encoding="utf-8",
            )
            inst = detect_brawl_online_install(bo)
            self.assertIsNotNone(inst)
            assert inst is not None
            self.assertEqual(inst.version, "0.2.36")
            self.assertIsNotNone(inst.sd_raw)
            assert inst.sd_raw is not None
            self.assertEqual(inst.sd_raw.parent.name, "pponline-sd")

            # Omit BorderlessFullscreen from GFX.ini: 0.2.36 defaults to True and PASSES audit;
            # OfflineInputDelay = 1 is reported as info (and isolated automatically during runs).
            (user / "Config" / "Dolphin.ini").write_text(
                "[Core]\nGFXBackend = Vulkan\nEmulationSpeed = 1.0\n"
                "[Display]\nFullscreen = True\nRenderToMain = False\n"
                "[DSP]\nBackend = WASAPI\n"
                "[Online]\nInputDelay = 2\nOfflineInputDelay = 1\n",
                encoding="utf-8",
            )
            (user / "Config" / "GFX.ini").write_text(
                "[Hardware]\nVSync = False\n[Hacks]\nImmediateXFBEnable = True\n",
                encoding="utf-8",
            )
            monitors = [MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)]
            rep = audit_dolphin_setup(
                user,
                install_kind="brawl_online",
                dolphin_version="0.2.36",
                launcher_settings_path=bo / "Settings",
                monitors=monitors,
            )
            self.assertTrue(rep.borderless_fullscreen)
            self.assertEqual(rep.online_offline_input_delay, 1)
            self.assertTrue(rep.online_offline_delay_enabled)
            self.assertEqual([f for f in rep.findings if f.severity in ("fail", "warn")], [])
            by_set = {f.setting: f for f in rep.findings}
            self.assertEqual(by_set["Fullscreen Mode"].severity, "pass")
            self.assertEqual(by_set["Fullscreen Mode"].actual, "Borderless Fullscreen")
            self.assertEqual(by_set["Dolphin.ini [Online] OfflineInputDelay"].severity, "info")
            self.assertIn("1f", by_set["Dolphin.ini [Online] OfflineInputDelay"].actual)

            # AuditReport.from_dict roundtrip preserves offline input delay fields
            rt = AuditReport.from_dict(rep.to_dict())
            assert rt is not None
            self.assertEqual(rt.online_offline_input_delay, 1)
            self.assertTrue(rt.online_offline_delay_enabled)

            # Older Brawl Online (< 0.2.35) defaults BorderlessFullscreen to False when omitted
            rep_old = audit_dolphin_setup(
                user,
                install_kind="brawl_online",
                dolphin_version="0.2.34",
                monitors=monitors,
            )
            self.assertFalse(rep_old.borderless_fullscreen)

            # Standalone Project+ Dolphin with BorderlessFullscreen = True still warns
            (user / "Config" / "GFX.ini").write_text(
                "[Hardware]\nVSync = False\n[Hacks]\nImmediateXFBEnable = True\n"
                "[Settings]\nBorderlessFullscreen = True\n",
                encoding="utf-8",
            )
            rep_pp = audit_dolphin_setup(user, install_kind="project_plus", monitors=monitors)
            self.assertTrue(
                any(f.setting == "GFX.ini [Settings] BorderlessFullscreen" and f.severity == "warn" for f in rep_pp.findings)
            )

            # Disagreement case A: Dolphin.ini OfflineInputDelay = 0 while Settings has offlineInputDelay=true & inputDelay=2
            (user / "Config" / "Dolphin.ini").write_text(
                "[Core]\nGFXBackend = Vulkan\nEmulationSpeed = 1.0\n"
                "[Display]\nFullscreen = True\n"
                "[Online]\nInputDelay = 2\nOfflineInputDelay = 0\n",
                encoding="utf-8",
            )
            rep_dis_a = audit_dolphin_setup(
                user,
                install_kind="brawl_online",
                dolphin_version="0.2.36",
                launcher_settings_path=bo / "Settings",
                monitors=monitors,
            )
            f_off_a = {f.setting: f for f in rep_dis_a.findings}["Dolphin.ini [Online] OfflineInputDelay"]
            self.assertEqual(f_off_a.actual, "0f")
            self.assertNotIn("<= 1f", f_off_a.actual)
            self.assertIn("expects 1f on next launch", f_off_a.message)

            # Disagreement case B: Dolphin.ini OfflineInputDelay = 2 while Settings explicitly disables offlineInputDelay
            (bo / "Settings").write_text(
                '{"lastRunVersion": "0.2.36", "settings": {"inputDelay": 2, "offlineInputDelay": false}}',
                encoding="utf-8",
            )
            (user / "Config" / "Dolphin.ini").write_text(
                "[Core]\nGFXBackend = Vulkan\nEmulationSpeed = 1.0\n"
                "[Display]\nFullscreen = True\n"
                "[Online]\nInputDelay = 2\nOfflineInputDelay = 2\n",
                encoding="utf-8",
            )
            rep_dis_b = audit_dolphin_setup(
                user,
                install_kind="brawl_online",
                dolphin_version="0.2.36",
                launcher_settings_path=bo / "Settings",
                monitors=monitors,
            )
            f_off_b = {f.setting: f for f in rep_dis_b.findings}["Dolphin.ini [Online] OfflineInputDelay"]
            self.assertIn("while launcher 'Same delay offline' is off", f_off_b.message)

    def test_audit_flags_high_latency_traps(self):
        with tempfile.TemporaryDirectory() as td:
            user = Path(td)
            cfg = user / "Config"
            cfg.mkdir(parents=True)
            (cfg / "Dolphin.ini").write_text(
                "[Core]\n"
                "GFXBackend = OGL\n"
                "RushFramePresentation = False\n"
                "SmoothEarlyPresentation = True\n"
                "EmulationSpeed = 1.0\n"
                "[Display]\n"
                "Fullscreen = False\n"
                "[DSP]\n"
                "Backend = Cubeb\n"
                "[Online]\n"
                "InputDelay = 0\n"
                "SessionBackend = gameplay\n",
                encoding="utf-8",
            )
            (cfg / "GFX.ini").write_text(
                "[Hardware]\n"
                "VSync = True\n"
                "[Hacks]\n"
                "ImmediateXFBEnable = False\n"
                "[Settings]\n"
                "BorderlessFullscreen = True\n",
                encoding="utf-8",
            )
            monitors = [
                MonitorInfo("DISPLAY1", "Test 144Hz", True, 1920, 1080, 60, 144),
            ]
            rep = audit_dolphin_setup(user, monitors=monitors)
            fails = {f.setting for f in rep.findings if f.severity == "fail"}
            self.assertIn("GFX.ini [Hardware] VSync", fails)
            self.assertIn("GFX.ini [Hacks] ImmediateXFBEnable", fails)
            self.assertIn("Dolphin.ini [Core] SmoothEarlyPresentation", fails)
            self.assertTrue(any("Test 144Hz" in s for s in fails))

    def test_audit_passes_clean_low_latency_brawl_online_config(self):
        with tempfile.TemporaryDirectory() as td:
            user = Path(td)
            cfg = user / "Config"
            cfg.mkdir(parents=True)
            (cfg / "Dolphin.ini").write_text(
                "[Core]\n"
                "GFXBackend = D3D\n"
                "RushFramePresentation = True\n"
                "SmoothEarlyPresentation = False\n"
                "PrecisionFrameTiming = True\n"
                "RollbackPresentPacing = False\n"
                "SyncGPU = False\n"
                "EmulationSpeed = 1.0\n"
                "[Display]\n"
                "Fullscreen = True\n"
                "RenderToMain = False\n"
                "[DSP]\n"
                "Backend = WASAPI\n"
                "[Online]\n"
                "InputDelay = 0\n"
                "SessionBackend = gameplay\n",
                encoding="utf-8",
            )
            (cfg / "GFX.ini").write_text(
                "[Hardware]\n"
                "VSync = False\n"
                "[Hacks]\n"
                "ImmediateXFBEnable = True\n"
                "EarlyXFBOutput = True\n"
                "CapImmediateXFB = False\n"
                "[Settings]\n"
                "BorderlessFullscreen = False\n",
                encoding="utf-8",
            )
            monitors = [
                MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240),
            ]
            rep = audit_dolphin_setup(user, monitors=monitors)
            self.assertEqual([f for f in rep.findings if f.severity in ("fail", "warn")], [])
            self.assertEqual(rep.primary_refresh_hz, 240)

    def test_audit_handles_zero_hz_virtual_monitor_and_bom_ini(self):
        with tempfile.TemporaryDirectory() as td:
            user = Path(td)
            cfg = user / "Config"
            cfg.mkdir(parents=True)
            # UTF-8 BOM on line 1
            (cfg / "Dolphin.ini").write_bytes(
                b"\xef\xbb\xbf[Core]\nGFXBackend = Vulkan\nEmulationSpeed = 1.0\n"
            )
            (cfg / "GFX.ini").write_bytes(
                b"\xef\xbb\xbf[Hardware]\nVSync = False\n[Hacks]\nImmediateXFBEnable = True\n"
            )
            monitors = [
                MonitorInfo("DISPLAY1", "Virtual RDP", True, 1920, 1080, 0, 60),
                MonitorInfo("DISPLAY2", "Desk 75Hz", False, 1920, 1080, 75, 75),
            ]
            rep = audit_dolphin_setup(user, monitors=monitors)
            self.assertEqual(rep.gfx_backend, "Vulkan")
            self.assertEqual(rep.primary_refresh_hz, 75)
            self.assertTrue(any("75 Hz displays" in f.message for f in rep.findings))

    def test_detect_brawl_online_install_finds_user_launcher_dol(self):
        with tempfile.TemporaryDirectory() as td:
            bo = Path(td)
            netplay = bo / "netplay"
            user = netplay / "User"
            (user / "Launcher").mkdir(parents=True)
            (user / "Wii").mkdir(parents=True)
            (user / "Config").mkdir(parents=True)
            (netplay / "Dolphin.exe").write_bytes(b"exe")
            (user / "Launcher" / "Project+ Offline Launcher.dol").write_bytes(b"dol")
            (user / "Wii" / "sd.raw").write_bytes(b"sd")
            iso = bo / "brawl.iso"
            iso.write_bytes(b"iso")
            (bo / "Settings").write_text(
                '{"lastRunVersion": "0.2.16", "settings": {"isoPath": "'
                + str(iso).replace("\\", "\\\\")
                + '"}}',
                encoding="utf-8",
            )
            inst = detect_brawl_online_install(bo)
            self.assertIsNotNone(inst)
            assert inst is not None
            self.assertEqual(inst.version, "0.2.16")
            self.assertEqual(inst.launcher_dol.name, "Project+ Offline Launcher.dol")
            self.assertEqual(inst.sd_raw.name, "sd.raw")
            self.assertEqual(inst.brawl_iso.name, "brawl.iso")

    def test_parse_toml_and_detect_emissary_recomp_install(self):
        with tempfile.TemporaryDirectory() as td:
            bo = Path(td)
            em = bo / "netplay" / "emissary-recomp"
            ver = em / "versions" / "v0.7.7"
            ud = em / "UserData"
            game = em / "game" / "DATA"
            online_user = bo / "netplay" / "User"
            ver.mkdir(parents=True)
            (ud / "Codes").mkdir(parents=True)
            game.mkdir(parents=True)
            (online_user / "Config").mkdir(parents=True)
            (ver / "WiiCompiled.exe").write_bytes(b"exe")
            (ud / "sd.raw").write_bytes(b"sd")
            (em / "current.json").write_text(
                '{"version": "v0.7.7", "program": "WiiCompiled.exe"}',
                encoding="utf-8",
            )
            game_posix = str(game).replace("\\", "/")
            (ud / "Config.toml").write_bytes(
                (
                    "\ufeff[paths]\n"
                    f'dvd_root = "{game_posix}" # inline comment\n'
                    "[video]\n"
                    "widescreen = true\n"
                    "resolution_multiplier = 2.25\n"
                    "msaa = 4\n"
                    'display_mode = "exclusive"\n'
                    "disabled_post_processing_paths = 0x0\n"
                    "frame_interpolation_fps = 180\n"
                    'frame_interpolation_mode = "predict"\n'
                ).encode("utf-8")
            )
            parsed = parse_toml(ud / "Config.toml")
            self.assertEqual(parsed["paths"]["dvd_root"], game_posix)
            self.assertEqual(parsed["video"]["resolution_multiplier"], 2.25)
            self.assertEqual(parsed["video"]["msaa"], 4)
            self.assertEqual(parsed["video"]["disabled_post_processing_paths"], 0)
            self.assertTrue(parsed["video"]["widescreen"])

            inst = detect_emissary_recomp_install(appdata_dir=bo)
            self.assertIsNotNone(inst)
            assert inst is not None
            self.assertEqual(inst.kind, "emissary_recomp")
            self.assertEqual(inst.version, "v0.7.7")
            self.assertEqual(inst.dolphin_exe.name, "WiiCompiled.exe")
            self.assertEqual(inst.emissary_game_dir.resolve(), game.resolve())
            self.assertEqual(inst.sd_raw.name, "sd.raw")
            self.assertEqual(inst.online_user_dir.resolve(), online_user.resolve())

    def test_audit_emissary_setup_flags_interpolate_and_vsync_and_passes_clean(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game = root / "game" / "DATA"
            game.mkdir(parents=True)
            ud = root / "UserData"
            ud.mkdir(parents=True)
            game_posix = str(game).replace("\\", "/")
            monitors = [MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)]

            # High-latency config: vsync=true, windowed, interpolate 180fps, 8x MSAA
            (ud / "Config.toml").write_text(
                f'[paths]\ndvd_root = "{game_posix}"\n'
                "[video]\n"
                "vsync = true\n"
                'display_mode = "windowed"\n'
                "frame_interpolation_fps = 180\n"
                'frame_interpolation_mode = "interpolate"\n'
                "resolution_multiplier = 4.5\n"
                "msaa = 8\n",
                encoding="utf-8",
            )
            bad = audit_emissary_setup(ud, emissary_version="v0.7.7", monitors=monitors)
            fails = {f.setting for f in bad.findings if f.severity == "fail"}
            warns = {f.setting for f in bad.findings if f.severity == "warn"}
            self.assertIn("Config.toml [video] vsync", fails)
            self.assertIn("Config.toml [video] frame_interpolation_mode", fails)
            self.assertIn("Config.toml [video] display_mode", warns)
            self.assertIn("Config.toml [video] Quality", warns)

            # Clean config: exclusive, vsync="auto", predict 180fps, 2.25x 4x MSAA
            (ud / "Config.toml").write_text(
                f'[paths]\ndvd_root = "{game_posix}"\n'
                "[video]\n"
                'vsync = "auto"\n'
                'display_mode = "exclusive"\n'
                "frame_interpolation_fps = 180\n"
                'frame_interpolation_mode = "predict"\n'
                "resolution_multiplier = 2.25\n"
                "msaa = 4\n"
                "anisotropy = 4\n",
                encoding="utf-8",
            )
            good = audit_emissary_setup(ud, emissary_version="v0.7.7", monitors=monitors)
            self.assertEqual([f for f in good.findings if f.severity in ("fail", "warn")], [])
            self.assertEqual(good.frame_interpolation_fps, 180)
            self.assertEqual(good.frame_interpolation_mode, "predict")
            self.assertEqual(good.display_mode, "exclusive")

    def test_audit_emissary_handles_non_finite_unrecognized_vsync_zero_fps_and_missing_toml(self):
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game = root / "game" / "DATA"
            game.mkdir(parents=True)
            ud = root / "UserData"
            ud.mkdir(parents=True)
            monitors = [MonitorInfo("DISPLAY1", "Test 144Hz", True, 1920, 1080, 144, 144)]

            # Missing Config.toml must emit a warning rather than silent PASS
            missing_rep = audit_emissary_setup(ud, monitors=monitors)
            self.assertTrue(
                any(f.setting == "Config.toml" and f.severity == "warn" for f in missing_rep.findings)
            )

            # Non-finite floats, unrecognized vsync, fps=0, relative dvd_root
            (ud / "Config.toml").write_text(
                '[paths]\ndvd_root = "game/DATA"\n'
                "[video]\n"
                'vsync = "weird_mode"\n'
                'display_mode = "fullscreen"\n'
                "frame_interpolation_fps = 0\n"
                "resolution_multiplier = nan\n"
                "msaa = inf\n",
                encoding="utf-8",
            )
            rep = audit_emissary_setup(ud, monitors=monitors)
            # Must serialize cleanly with allow_nan=False
            _json.dumps(rep.to_dict(), allow_nan=False)
            by_setting = {f.setting: f for f in rep.findings}
            self.assertEqual(by_setting["Config.toml [video] vsync"].severity, "warn")
            self.assertEqual(by_setting["Config.toml [video] display_mode"].severity, "pass")
            self.assertEqual(by_setting["Config.toml [video] frame_interpolation_fps"].actual, "Off (60 FPS)")
            self.assertEqual(by_setting["Config.toml [paths] dvd_root"].severity, "pass")

    def test_emissary_v0710_game_json_direct_iso_detection_and_audit(self):
        with tempfile.TemporaryDirectory() as td:
            bo = Path(td)
            em = bo / "netplay" / "emissary-recomp"
            ver = em / "versions" / "v0.7.10"
            ud = em / "UserData"
            online_user = bo / "netplay" / "User"
            ver.mkdir(parents=True)
            (ud / "Codes").mkdir(parents=True)
            (online_user / "Config").mkdir(parents=True)
            (ver / "WiiCompiled.exe").write_bytes(b"exe")
            (ud / "sd.raw").write_bytes(b"sd")
            iso = bo / "Brawl.iso"
            iso.write_bytes(b"RSBE01")
            (em / "current.json").write_text(
                '{"version": "v0.7.10", "program": "WiiCompiled.exe"}',
                encoding="utf-8",
            )
            (em / "game.json").write_text(
                '{"image": true, "iso": "' + str(iso).replace("\\", "\\\\") + '"}',
                encoding="utf-8",
            )
            # v0.7.10 Config.toml has no dvd_root and no extracted game/DATA folder
            (ud / "Config.toml").write_text(
                "[video]\n"
                'vsync = "auto"\n'
                'display_mode = "exclusive"\n'
                "frame_interpolation_fps = 0\n"
                "resolution_multiplier = 2.25\n"
                "msaa = 4\n",
                encoding="utf-8",
            )
            inst = detect_emissary_recomp_install(appdata_dir=bo)
            self.assertIsNotNone(inst)
            assert inst is not None
            self.assertEqual(inst.version, "v0.7.10")
            self.assertEqual(inst.emissary_game_dir.resolve(), iso.resolve())

            monitors = [MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)]
            rep = audit_emissary_setup(ud, emissary_version="v0.7.10", monitors=monitors)
            by_setting = {f.setting: f for f in rep.findings}
            self.assertEqual(by_setting["Config.toml [paths] dvd_root"].severity, "pass")
            self.assertIn("disc image", by_setting["Config.toml [paths] dvd_root"].actual)
            self.assertEqual([f for f in rep.findings if f.severity in ("fail", "warn")], [])

            # Legacy v0.7.7 install: game.json has "iso" WITHOUT "image": true AND game/DATA exists
            # -> must prefer extracted game/DATA over raw .iso!
            from pplus_lag_test.config_audit import resolve_emissary_metadata

            legacy_data = em / "game" / "DATA"
            legacy_data.mkdir(parents=True)
            (em / "game.json").write_text(
                '{"iso": "' + str(iso).replace("\\", "\\\\") + '"}',
                encoding="utf-8",
            )
            _, _, res_legacy_game, _, _ = resolve_emissary_metadata(user_dir=ud)
            self.assertIsNotNone(res_legacy_game)
            assert res_legacy_game is not None
            self.assertEqual(res_legacy_game.resolve(), legacy_data.resolve())

    def test_detect_brawlback_install_and_redacts_auth_fields(self):
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bb = root / "Brawlback Client"
            dolphin = bb / "Dolphin"
            user = dolphin / "User"
            (user / "Launcher").mkdir(parents=True)
            (user / "Config").mkdir(parents=True)
            (user / "GameSettings").mkdir(parents=True)
            (bb / "GameConfigs" / "project-plus").mkdir(parents=True)
            (dolphin / "Dolphin.exe").write_bytes(b"exe")
            (user / "Launcher" / "Project+ Offline Launcher.dol").write_bytes(b"dol")
            (user / "Launcher" / "Project+ Netplay Launcher.dol").write_bytes(b"dol")
            (bb / ".brawlback-release.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
            (bb / "GameConfigs" / "project-plus" / "game.json").write_text('{"key": "project-plus"}', encoding="utf-8")
            iso = root / "brawl.iso"
            sd = root / "sd.raw"
            iso.write_bytes(b"iso")
            sd.write_bytes(b"sd")

            secret_token = "SUPER_SECRET_JWT_TOKEN_DO_NOT_LEAK"
            secret_email = "private-owner@example.invalid"
            client_dir = root / "ClientData"
            client_dir.mkdir()
            client_json = client_dir / "brawlback-client.json"
            client_json.write_text(
                _json.dumps(
                    {
                        "token": secret_token,
                        "user": {
                            "id": "u-1",
                            "username": "secretuser",
                            "display_name": "Secret User",
                            "email": secret_email,
                        },
                        "settings": {
                            "serverUrl": "https://private.invalid",
                            "brawlIsoPath": str(iso),
                            "projectPlusSdPath": str(sd),
                            "videoBackend": "Vulkan",
                            "startFullscreen": True,
                            "aspectRatio": 5,
                            "internalResolution": 3,
                            "latencyMode": "safe",
                            "latencyOverrideEnabled": False,
                            "latencyOverrideDelay": 1,
                            "latencyOverrideRollback": 5,
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Strict allowlist check on read_brawlback_client_settings
            parsed = read_brawlback_client_settings(client_json)
            parsed_dump = _json.dumps(parsed)
            self.assertNotIn(secret_token, parsed_dump)
            self.assertNotIn(secret_email, parsed_dump)
            self.assertNotIn("serverUrl", parsed)
            self.assertEqual(parsed["videoBackend"], "Vulkan")
            self.assertTrue(parsed["startFullscreen"])
            self.assertEqual(parsed["internalResolution"], 3)

            inst = detect_brawlback_install(install_dir=bb, client_data_dir=client_dir)
            self.assertIsNotNone(inst)
            assert inst is not None
            self.assertEqual(inst.kind, "brawlback")
            self.assertEqual(inst.version, "1.0.0")
            self.assertEqual(inst.dolphin_exe.name, "Dolphin.exe")
            self.assertEqual(inst.launcher_dol.name, "Project+ Offline Launcher.dol")
            self.assertEqual(inst.brawl_iso.resolve(), iso.resolve())
            self.assertEqual(inst.sd_raw.resolve(), sd.resolve())

            rep = audit_dolphin_setup(
                user,
                install_kind="brawlback",
                dolphin_version=inst.version,
                launcher_settings_path=inst.launcher_settings_path,
                monitors=[MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)],
            )
            rep_dump = _json.dumps(rep.to_dict(), allow_nan=False)
            self.assertNotIn(secret_token, rep_dump)
            self.assertNotIn(secret_email, rep_dump)
            self.assertEqual(rep.gfx_backend, "Vulkan")
            self.assertTrue(rep.fullscreen)
            self.assertEqual(rep.brawlback_internal_resolution, 3)

    def test_audit_brawlback_overlays_client_settings_and_checks_determinism(self):
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            user = root / "User"
            (user / "Config").mkdir(parents=True)
            (user / "GameSettings").mkdir(parents=True)
            # Sparse Dolphin.ini/GFX.ini (as shipped by Brawlback v1.0.0)
            (user / "Config" / "Dolphin.ini").write_text("[DSP]\nVolume = 8\n", encoding="utf-8")
            (user / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = True\n", encoding="utf-8")
            (user / "GameSettings" / "ID-Project+ Offline Launcher.ini").write_text(
                "[Core]\nGPUDeterminismMode = fake-completion\nMMU = False\n",
                encoding="utf-8",
            )
            client_json = root / "brawlback-client.json"
            client_json.write_text(
                _json.dumps(
                    {
                        "settings": {
                            "videoBackend": "OGL",
                            "startFullscreen": False,
                            "internalResolution": 6,
                            "latencyMode": "safe",
                            "latencyOverrideEnabled": True,
                            "latencyOverrideDelay": 2,
                            "latencyOverrideRollback": 4,
                        }
                    }
                ),
                encoding="utf-8",
            )
            monitors = [MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)]
            bad = audit_dolphin_setup(
                user,
                install_kind="brawlback",
                dolphin_version="1.0.0",
                launcher_settings_path=client_json,
                monitors=monitors,
            )
            fails = {f.setting for f in bad.findings if f.severity == "fail"}
            warns = {f.setting for f in bad.findings if f.severity == "warn"}
            self.assertIn("GFX.ini [Hardware] VSync", fails)
            self.assertIn("Brawlback Client videoBackend", warns)
            self.assertIn("Brawlback Client startFullscreen", warns)
            self.assertIn("Brawlback Internal Resolution", warns)
            self.assertEqual(bad.online_input_delay, 2)
            self.assertEqual(bad.online_input_delay_label, "Manual (2f delay / 4f rollback)")
            self.assertEqual(bad.brawlback_gpu_determinism, "fake-completion")

            # Now clean Brawlback setup: Vulkan, fullscreen, 3x res, VSync off, Auto (Safe)
            (user / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = False\n", encoding="utf-8")
            client_json.write_text(
                _json.dumps(
                    {
                        "settings": {
                            "videoBackend": "Vulkan",
                            "startFullscreen": True,
                            "internalResolution": 3,
                            "latencyMode": "safe",
                            "latencyOverrideEnabled": False,
                        }
                    }
                ),
                encoding="utf-8",
            )
            good = audit_dolphin_setup(
                user,
                install_kind="brawlback",
                dolphin_version="1.0.0",
                launcher_settings_path=client_json,
                monitors=monitors,
            )
            self.assertEqual([f for f in good.findings if f.severity in ("fail", "warn")], [])
            self.assertEqual(good.online_input_delay_label, brawlback_latency_label("safe"))

    def test_brawlback_edge_cases_bom_empty_backend_auto_res_mmu_and_from_dict(self):
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            user = root / "User"
            (user / "Config").mkdir(parents=True)
            (user / "GameSettings").mkdir(parents=True)
            # Empty GFXBackend = must default to Vulkan; InternalResolution = 0 -> Auto (Window Size)
            (user / "Config" / "Dolphin.ini").write_text("[Core]\nGFXBackend =\n", encoding="utf-8")
            (user / "Config" / "GFX.ini").write_text(
                "[Hardware]\nVSync = False\n[Settings]\nInternalResolution = 0\n",
                encoding="utf-8",
            )
            # MMU = True must warn even when GPUDeterminismMode = fake-completion
            (user / "GameSettings" / "ID-Project+ Offline Launcher.ini").write_bytes(
                b"\xef\xbb\xbf[Core]\nGPUDeterminismMode = fake-completion\nMMU = True\n"
            )
            monitors = [MonitorInfo("DISPLAY1", "Test 240Hz", True, 1920, 1080, 240, 240)]
            rep = audit_dolphin_setup(user, install_kind="brawlback", monitors=monitors)
            self.assertEqual(rep.gfx_backend, "Vulkan")
            by_set = {f.setting: f for f in rep.findings}
            self.assertEqual(by_set["Brawlback Internal Resolution"].severity, "info")
            self.assertEqual(by_set["Brawlback Internal Resolution"].actual, "Auto (Window Size)")
            self.assertEqual(by_set["Brawlback Rollback Execution"].severity, "warn")

            # UTF-8 BOM on brawlback-client.json + Metal backend + AuditReport.from_dict roundtrip
            client_json = root / "brawlback-client.json"
            client_json.write_bytes(
                b"\xef\xbb\xbf"
                + _json.dumps(
                    {
                        "settings": {
                            "videoBackend": "metal",
                            "startFullscreen": True,
                            "internalResolution": 2,
                            "latencyOverrideEnabled": True,
                            "latencyOverrideDelay": 2,
                            "latencyOverrideRollback": 4,
                        }
                    }
                ).encode("utf-8")
            )
            rep_mac = audit_dolphin_setup(
                user,
                install_kind="brawlback",
                dolphin_version="1.0.0",
                launcher_settings_path=client_json,
                monitors=monitors,
            )
            self.assertEqual(rep_mac.gfx_backend, "Metal")
            rehydrated = AuditReport.from_dict(rep_mac.to_dict())
            self.assertIsNotNone(rehydrated)
            assert rehydrated is not None
            self.assertEqual(rehydrated.install_kind, "brawlback")
            self.assertEqual(rehydrated.brawlback_override_delay, 2)
            self.assertEqual(rehydrated.brawlback_override_rollback, 4)
            self.assertEqual(rehydrated.primary_refresh_hz, 240.0)

    def test_emissary_missing_dvd_root_and_brawlback_rush_audit_and_fractional_hz(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # EmissaryRecomp with missing dvd_root must not raise NameError
            em_user = root / "Emissary" / "UserData"
            em_user.mkdir(parents=True)
            (em_user / "Config.toml").write_text('[video]\ndisplay_mode = "exclusive"\n', encoding="utf-8")
            mon_5994 = MonitorInfo("\\\\.\\DISPLAY1", "ZOWIE XL", True, 1920, 1080, 59.94, 59.94)
            rep_em = audit_emissary_setup(em_user, monitors=[mon_5994])
            self.assertAlmostEqual(rep_em.primary_refresh_hz, 59.94, places=2)
            dvd_findings = [f for f in rep_em.findings if "dvd_root" in f.setting]
            self.assertEqual(len(dvd_findings), 1)
            self.assertEqual(dvd_findings[0].severity, "fail")

            # Brawlback and Project+ Dolphin both audit RushFramePresentation & SmoothEarlyPresentation
            bb_user = root / "Brawlback" / "User"
            (bb_user / "Config").mkdir(parents=True)
            (bb_user / "Config" / "Dolphin.ini").write_text(
                "[Core]\nRushFramePresentation = False\nSmoothEarlyPresentation = True\n",
                encoding="utf-8",
            )
            (bb_user / "Config" / "GFX.ini").write_text("[Hardware]\nVSync = False\n", encoding="utf-8")
            for kind in ("brawlback", "project_plus"):
                rep_d = audit_dolphin_setup(bb_user, install_kind=kind, monitors=[mon_5994])
                self.assertFalse(rep_d.rush_frame_presentation)
                self.assertTrue(rep_d.smooth_early_presentation)
                by_set = {f.setting: f for f in rep_d.findings}
                self.assertEqual(by_set["Dolphin.ini [Core] RushFramePresentation"].severity, "warn")
                self.assertEqual(by_set["Dolphin.ini [Core] SmoothEarlyPresentation"].severity, "fail")


if __name__ == "__main__":
    unittest.main()
