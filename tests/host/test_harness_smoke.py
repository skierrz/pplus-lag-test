"""Host-side unit tests for the Dolphin test harness and screenshot helpers."""
import os
import struct
import sys
import tempfile
import unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS = os.path.join(ROOT, "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import emu  # noqa: E402
import nav  # noqa: E402
import shots  # noqa: E402


def _make_solid_png(path, width, height, rgb):
    def chunk(kind, body):
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(row * height)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", ihdr))
        f.write(chunk(b"IDAT", idat))
        f.write(chunk(b"IEND", b""))


class TestEmuSafety(unittest.TestCase):
    def test_update_and_read_ini_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            ini_path = os.path.join(td, "Config", "Dolphin.ini")
            emu.update_ini(ini_path, {
                "Core": {"SIDevice0": "6", "SIDevice1": "0", "SIDevice2": "0", "SIDevice3": "0"},
                "SDL_Hints": {"SDL_JOYSTICK_HIDAPI_GAMECUBE": "0"},
            })
            self.assertEqual(emu.read_ini_value(ini_path, "Core", "SIDevice0"), "6")
            self.assertEqual(emu.read_ini_value(ini_path, "SDL_Hints", "SDL_JOYSTICK_HIDAPI_GAMECUBE"), "0")
            emu.check_pads(ini_path, ["-C", "Dolphin.Core.SIDevice0=6"])

    def test_check_pads_rejects_gc_adapter_ini(self):
        with tempfile.TemporaryDirectory() as td:
            ini_path = os.path.join(td, "Dolphin.ini")
            emu.update_ini(ini_path, {
                "Core": {"SIDevice0": "12", "SIDevice1": "0", "SIDevice2": "0", "SIDevice3": "0"},
                "SDL_Hints": {"SDL_JOYSTICK_HIDAPI_GAMECUBE": "0"},
            })
            with self.assertRaises(SystemExit):
                emu.check_pads(ini_path, [])

    def test_check_pads_rejects_gc_adapter_cli_override(self):
        with tempfile.TemporaryDirectory() as td:
            ini_path = os.path.join(td, "Dolphin.ini")
            emu.update_ini(ini_path, {
                "Core": {"SIDevice0": "6", "SIDevice1": "0", "SIDevice2": "0", "SIDevice3": "0"},
                "SDL_Hints": {"SDL_JOYSTICK_HIDAPI_GAMECUBE": "0"},
            })
            with self.assertRaises(SystemExit):
                emu.check_pads(ini_path, ["-C", "Dolphin.Core.SIDevice1=12"])


class TestShotsAndNav(unittest.TestCase):
    def test_png_luma_black_and_white(self):
        with tempfile.TemporaryDirectory() as td:
            black = os.path.join(td, "black.png")
            white = os.path.join(td, "white.png")
            _make_solid_png(black, 8, 8, (0, 0, 0))
            _make_solid_png(white, 8, 8, (255, 255, 255))
            self.assertAlmostEqual(shots.mean_luma(black), 0.0, places=3)
            self.assertAlmostEqual(shots.mean_luma(white), 255.0, places=3)

    def test_stick_toward_neutral_on_target(self):
        self.assertEqual(nav.stick_toward(1.0, 2.0, 1.0, 2.0), (128, 128))
        sx, sy = nav.stick_toward(0.0, 0.0, 10.0, 0.0)
        self.assertEqual((sx, sy), (228, 128))


if __name__ == "__main__":
    unittest.main()
