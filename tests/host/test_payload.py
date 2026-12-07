"""Host unit tests for the Project+ 3.2.1 PowerPC lag-test payload generator."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pplus_lag_test.payload import (  # noqa: E402
    ASL_MASK_WORD_INDEX,
    DEFAULT_STAGE_PRESET,
    GCT_FOOTER,
    GCT_HEADER,
    HOOK_CAM_G3D_FOV_ADDR,
    HOOK_CAM_GX_FOV_ADDR,
    HOOK_IP_PAD_UPDATE_ADDR,
    HOOK_PATCHES,
    HOOK_POST_RENDER_ADDR,
    HOOK_SET_NEXT_SEQ_ADDR,
    HOOK_SQVSMELEE_STATE15_ADDR,
    PATCH_NAME,
    PAYLOAD_BASE,
    PAYLOAD_WORDS,
    STAGE_ID_WORD_INDEX,
    STAGE_PRESETS,
    STATE_BASE,
    assemble_payload,
    build_gecko_code_bytes,
    dolphin_dol_game_id,
    encode_ppc_branch,
    find_devkitppc_bin,
    generate_rsbe01_ini,
    parse_gecko_codelist_limit,
    patch_gct_bytes,
    payload_words_for_stage,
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
        self.assertEqual(syms["hook_ip_pad_update"], HOOK_IP_PAD_UPDATE_ADDR)
        self.assertEqual(syms["hook_post_render"], HOOK_POST_RENDER_ADDR)
        self.assertEqual(syms["hook_cam_g3d_fov"], HOOK_CAM_G3D_FOV_ADDR)
        self.assertEqual(syms["hook_cam_gx_fov"], HOOK_CAM_GX_FOV_ADDR)
        self.assertEqual(
            (syms["patch_asl_mask"] - PAYLOAD_BASE) // 4,
            ASL_MASK_WORD_INDEX,
        )
        self.assertEqual(
            (syms["patch_stage_id"] - PAYLOAD_BASE) // 4,
            STAGE_ID_WORD_INDEX,
        )

    def test_branch_encodings(self):
        self.assertEqual(
            encode_ppc_branch(0x8002D644, HOOK_SET_NEXT_SEQ_ADDR, link=False),
            HOOK_PATCHES[0].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x806DCE28, HOOK_SQVSMELEE_STATE15_ADDR, link=False),
            HOOK_PATCHES[1].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x800176A4, HOOK_IP_PAD_UPDATE_ADDR, link=True),
            HOOK_PATCHES[4].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x800179B4, HOOK_POST_RENDER_ADDR, link=True),
            HOOK_PATCHES[5].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x80019438, HOOK_CAM_G3D_FOV_ADDR, link=False),
            HOOK_PATCHES[6].new_word,
        )
        self.assertEqual(
            encode_ppc_branch(0x80018E80, HOOK_CAM_GX_FOV_ADDR, link=False),
            HOOK_PATCHES[7].new_word,
        )
        with self.assertRaises(ValueError):
            encode_ppc_branch(0x80000000, 0x80000002)

    def test_stage_preset_word_patching(self):
        self.assertEqual(payload_words_for_stage(DEFAULT_STAGE_PRESET), PAYLOAD_WORDS)
        gs = payload_words_for_stage("training_greenscreen")
        self.assertEqual(gs[ASL_MASK_WORD_INDEX], 0x63258000)  # ori r5, r25, 0x8000 (unsigned)
        self.assertEqual(gs[STAGE_ID_WORD_INDEX], 0x38800037)  # li r4, 0x37
        fd = payload_words_for_stage("final_destination")
        self.assertEqual(fd[ASL_MASK_WORD_INDEX], 0x63250000)  # clears ASL mask to 0x0000
        self.assertEqual(fd[STAGE_ID_WORD_INDEX], 0x38800002)
        for key in STAGE_PRESETS:
            patched = payload_words_for_stage(key)
            self.assertEqual(len(patched), len(PAYLOAD_WORDS))
        with self.assertRaises(ValueError):
            payload_words_for_stage("nonexistent_stage")

    def test_gecko_gct_patching_and_codelist_limit(self):
        base_gct = GCT_HEADER + b"\x04\x00\x10\x00\x60\x00\x00\x00" + GCT_FOOTER
        code_bytes = build_gecko_code_bytes(stage_preset="training_greenscreen")
        self.assertEqual(len(code_bytes) % 8, 0)
        # Verify patched training_greenscreen instruction words appear in Gecko payload
        self.assertIn(b"\x63\x25\x80\x00", code_bytes)
        self.assertIn(b"\x38\x80\x00\x37", code_bytes)

        patched = patch_gct_bytes(base_gct, stage_preset="training_greenscreen", max_gct_bytes=4096)
        self.assertTrue(patched.startswith(GCT_HEADER))
        self.assertTrue(patched.endswith(GCT_FOOTER))
        self.assertEqual(len(patched) % 8, 0)
        self.assertEqual(len(patched), len(base_gct) + len(code_bytes))

        with self.assertRaises(ValueError):
            patch_gct_bytes(base_gct, max_gct_bytes=64)
        with self.assertRaises(ValueError):
            patch_gct_bytes(b"\x00" * 16)
        with self.assertRaises(ValueError):
            patch_gct_bytes(GCT_HEADER + b"\x00" * 8)

        gc_txt = "RSBE??:\ncodeliststart = 80566528\ncodelistend = 80580000\nhooktype = 7\n"
        self.assertEqual(parse_gecko_codelist_limit(gc_txt), 0x80580000 - 0x80566528)

        # Embedded F0000000 00000000 inside a C2 ASM block or 6620NNNN skip blob must NOT truncate the GCT
        fake_c2_with_footer_bytes = (
            b"\xC2\x01\x00\x00\x00\x00\x00\x02"
            + GCT_FOOTER  # data word inside C2 payload
            + b"\x60\x00\x00\x00\x00\x00\x00\x00"
        )
        fake_goto_blob = (
            b"\x66\x20\x00\x01\x00\x00\x00\x00"
            + GCT_FOOTER  # inline table bytes skipped by 66200001
        )
        trailing_code = b"\x04\x00\x20\x00\x38\x60\x00\x01"
        complex_gct = GCT_HEADER + fake_c2_with_footer_bytes + fake_goto_blob + trailing_code + GCT_FOOTER
        patched_complex = patch_gct_bytes(complex_gct)
        self.assertIn(trailing_code, patched_complex)
        self.assertTrue(patched_complex.endswith(GCT_FOOTER))
        self.assertEqual(len(patched_complex), len(complex_gct) + len(build_gecko_code_bytes()))

        # Empty or overflowing custom words rejected cleanly
        with self.assertRaises(ValueError):
            build_gecko_code_bytes(words=())
        with self.assertRaises(ValueError):
            build_gecko_code_bytes(words=(0x60000000,) * 500)

        # BOM + inline comments + multi-section gc.txt selects RSBE section
        multi_gc_txt = (
            "\ufeffOTHER:\ncodeliststart = 80000000\ncodelistend = 80001000\n"
            "RSBE??:\ncodeliststart = 80566528 # start\ncodelistend = 80580000 ; end\n"
        )
        self.assertEqual(parse_gecko_codelist_limit(multi_gc_txt), 0x80580000 - 0x80566528)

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
        self.assertIn("0x800176A4:dword:", first)
        self.assertIn(":0x48033349", first)
        self.assertIn("0x800179B4:dword:", first)
        self.assertIn(":0x4801FB29", first)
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
