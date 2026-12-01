"""Host unit tests for Brawl Online Dolphin, EmissaryRecomp, and Project+ Dolphin setup auditing."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.config_audit import (  # noqa: E402
    DELAY_FIXED_ZERO,
    DELAY_PROFILE_AGGRESSIVE,
    DELAY_PROFILE_NORMAL,
    DELAY_PROFILE_SMOOTH,
    MonitorInfo,
    audit_dolphin_setup,
    audit_emissary_setup,
    brawl_online_delay_for_ping,
    brawl_online_delay_label,
    detect_brawl_online_install,
    detect_emissary_recomp_install,
    parse_toml,
)


class ConfigAuditTests(unittest.TestCase):
    def test_brawl_online_delay_thresholds(self):
        # Normal Auto: GameRTT = ping + 16.683 ms; <90 -> 1f, <140 -> 2f, <190 -> 3f, <250 -> 4f
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 20.0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 73.0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 74.0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 123.0), 2)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 124.0), 3)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 173.0), 3)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_NORMAL, 174.0), 4)

        # Aggressive Auto: <115 -> 1f, <165 -> 2f
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_AGGRESSIVE, 98.0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_AGGRESSIVE, 99.0), 2)

        # Smooth Auto: <45 -> 1f, <95 -> 2f
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_SMOOTH, 28.0), 1)
        self.assertEqual(brawl_online_delay_for_ping(DELAY_PROFILE_SMOOTH, 29.0), 2)

        # Fixed overrides
        self.assertEqual(brawl_online_delay_for_ping(DELAY_FIXED_ZERO, 150.0), 0)
        self.assertEqual(brawl_online_delay_for_ping(2, 10.0), 2)
        self.assertEqual(brawl_online_delay_label(0), "Auto (Normal)")
        self.assertEqual(brawl_online_delay_label(-3), "Fixed 0 frames")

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


if __name__ == "__main__":
    unittest.main()
