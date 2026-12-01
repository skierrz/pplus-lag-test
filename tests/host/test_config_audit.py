"""Host unit tests for Brawl Online and Project+ Dolphin setup auditing."""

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
    brawl_online_delay_for_ping,
    brawl_online_delay_label,
    detect_brawl_online_install,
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


if __name__ == "__main__":
    unittest.main()
