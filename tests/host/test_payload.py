"""Host unit tests for the Project+ 3.2.1 PowerPC lag-test payload generator."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.payload import (  # noqa: E402
    HOOK_GX_COPY_DISP_ADDR,
    HOOK_PATCHES,
    HOOK_SET_NEXT_SEQ_ADDR,
    HOOK_SQVSMELEE_STATE15_ADDR,
    PATCH_NAME,
    PAYLOAD_BASE,
    PAYLOAD_WORDS,
    STATE_BASE,
    assemble_payload,
    dolphin_dol_game_id,
    encode_ppc_branch,
    find_devkitppc_bin,
    generate_rsbe01_ini,
    write_rsbe01_ini,
)


class PayloadTests(unittest.TestCase):
    def test_payload_fits_below_state_block(self):
        end = PAYLOAD_BASE + len(PAYLOAD_WORDS) * 4
        self.assertLessEqual(end, STATE_BASE)

    def test_devkitppc_assembly_matches_embedded_words(self):
        devkit = find_devkitppc_bin()
        if devkit is None:
            self.skipTest("devkitPPC not installed on this host")
        words, syms = assemble_payload(devkit)
        self.assertEqual(words, PAYLOAD_WORDS)
        self.assertEqual(syms["hook_set_next_seq"], HOOK_SET_NEXT_SEQ_ADDR)
        self.assertEqual(syms["hook_sqvsmelee_state15"], HOOK_SQVSMELEE_STATE15_ADDR)
        self.assertEqual(syms["hook_gx_copy_disp"], HOOK_GX_COPY_DISP_ADDR)

    def test_branch_encodings(self):
        self.assertEqual(
            encode_ppc_branch(0x8002D640, HOOK_SET_NEXT_SEQ_ADDR, link=False),
            HOOK_PATCHES[0].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x806DCE28, HOOK_SQVSMELEE_STATE15_ADDR, link=False),
            HOOK_PATCHES[1].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x80023FE0, HOOK_GX_COPY_DISP_ADDR, link=True),
            HOOK_PATCHES[4].new_word,
        )
        with self.assertRaises(ValueError):
            encode_ppc_branch(0x80000000, 0x80000002)

    def test_dolphin_dol_game_id(self):
        self.assertEqual(
            dolphin_dol_game_id("Project+ Offline Launcher.dol"),
            "ID-Project+ Offline Launcher",
        )
        self.assertEqual(
            dolphin_dol_game_id(r"C:\Games\Launcher\Project+ Launcher.dol"),
            "ID-Project+ Launcher",
        )

    def test_generate_rsbe01_ini_merges_and_is_idempotent(self):
        existing = (
            "[Core]\n"
            "CPUThread = True\n\n"
            "[OnFrame]\n"
            "$Unrelated Patch\n"
            "0x80001000:dword:0x60000000:0x00000000\n\n"
            "[OnFrame_Enabled]\n"
            "$Unrelated Patch\n"
        )
        first = generate_rsbe01_ini(existing_ini=existing)
        self.assertIn("$Unrelated Patch", first)
        self.assertIn(f"${PATCH_NAME}", first)
        self.assertIn("0x80023FE0:dword:", first)
        self.assertIn(":0x481CDD45", first)
        # Re-merging should not duplicate entries
        second = generate_rsbe01_ini(existing_ini=first)
        self.assertEqual(second.count(f"${PATCH_NAME}"), 2)  # [OnFrame] + [OnFrame_Enabled]

    def test_write_rsbe01_ini_emits_all_three_targets(self):
        with tempfile.TemporaryDirectory() as td:
            paths = write_rsbe01_ini(td, launcher_path="Project+ Offline Launcher.dol")
            names = {p.name for p in paths}
            self.assertEqual(
                names,
                {"RSBE01.ini", "00000000.ini", "ID-Project+ Offline Launcher.ini"},
            )
            for p in paths:
                self.assertTrue(p.is_file())


if __name__ == "__main__":
    unittest.main()
