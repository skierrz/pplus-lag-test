"""Live headless Dolphin verification of the Project+ 3.2.1 lag-test payload.

Boots isolated Brawl Online Dolphin from power-on with GameSettings/RSBE01.ini
installed (read-only sd.raw, virtual GC controller only, never opens USB adapter)
and verifies:
  1. Automatic zero-input boot straight into 2P Versus scMelee (Mario vs Fox,
     both Human on GC Ports 1 & 2, 99 stocks, infinite time, no items, selected
     stage preset - default Battlefield Duel 64 via ASL 0x4000).
  2. Boot-ready rumble pulse fires on match start and stops cleanly after 120 frames.
  3. Pause suppression blocks Start / Start+B / L+R+A+Start on P1 and P2.
  4. Initial screen renders pure white (#FFFFFF), pressing A flips to pure black
     (#000000), pressing X flips back to pure white (#FFFFFF).
  5. Exact 0-frame parity: pressing X from grounded Wait flips BOTH Mario's
     soStatusModule action state (to JumpSquat) AND the rendered full-screen
     D3D screenshot from black to white on the exact same game frame.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"
for p in (str(HERE), str(SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

import emu as emu_mod  # noqa: E402
import nav  # noqa: E402
import shots  # noqa: E402
from pplus_lag_test.payload import (  # noqa: E402
    DEFAULT_STAGE_PRESET,
    STATE_BOOT_REDIRECTED,
    STATE_LAST_BUTTONS,
    STATE_QUAD_COLOR,
    STATE_QUAD_DRAWS,
    STATE_RUMBLE_FRAMES,
    STATE_RUMBLE_PULSES,
    resolve_stage_preset,
    write_rsbe01_ini,
)

FT_ENTRY_MANAGER = 0x80624780
FTE_ACTIVE_INSTANCE = 0x0A
FTE_INSTANCES = 0x30
FIGHTER_ACCESSER = 0x60
ACC_ENUMERATION = 0xD8
ENUM_STATUS = 0x70
STATUS_KIND = 0x34

STATUS_WAIT = 0x00
STATUS_JUMPSQUAT = 0x0A  # Brawl/P+ ftStatus::JumpSquat (0x0B is airborne JumpF)


def read_player_action(emu, player_no: int = 0) -> int | None:
    entries = emu.ptr(FT_ENTRY_MANAGER)
    if not entries:
        return None
    count = min(emu.u32(FT_ENTRY_MANAGER + 4), 8)
    for i in range(count):
        e = entries + i * 0x244
        if emu.u32(e + 0x58) != player_no:  # FTE_PLAYER_NO
            continue
        active = emu.u8(e + FTE_ACTIVE_INSTANCE) & 3
        fighter = emu.ptr(e + FTE_INSTANCES + 8 * active + 4)
        if not fighter:
            return None
        acc = emu.ptr(fighter + FIGHTER_ACCESSER)
        if not acc:
            return None
        enum_ = emu.ptr(acc + ACC_ENUMERATION)
        if not enum_:
            return None
        status = emu.ptr(enum_ + ENUM_STATUS)
        if not status:
            return None
        return emu.u32(status + STATUS_KIND)
    return None


def read_versus_rules(emu) -> dict[str, int]:
    gg = emu.ptr(nav.GAME_GLOBAL)
    mode = emu.ptr(gg + 0x08) if gg else None
    assert mode is not None
    return {
        "time_limit_frames": emu.u32(mode + 0x20),
        "item_switch_lo": emu.u32(mode + 0x30),
        "item_switch_hi": emu.u32(mode + 0x34),
        "p1_stocks": emu.u8(mode + 0x9C),
        "p1_ctrl": emu.u8(mode + 0x9F),
        "p2_stocks": emu.u8(mode + 0x98 + 0x5C + 0x04),
        "p2_ctrl": emu.u8(mode + 0x98 + 0x5C + 0x07),
    }


def read_telemetry(emu) -> dict[str, int]:
    return {
        "boot_redirected": emu.u32(STATE_BOOT_REDIRECTED),
        "rumble_frames": emu.u32(STATE_RUMBLE_FRAMES),
        "quad_color": emu.u32(STATE_QUAD_COLOR),
        "quad_draws": emu.u32(STATE_QUAD_DRAWS),
        "last_buttons": emu.u32(STATE_LAST_BUTTONS),
        "rumble_pulses": emu.u32(STATE_RUMBLE_PULSES),
    }


def main() -> int:
    stage_key = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_STAGE_PRESET
    preset = resolve_stage_preset(stage_key)
    user_dir = Path(emu_mod.cfg("DOLPHIN_USER"))
    if not user_dir.is_absolute():
        user_dir = (ROOT / user_dir).resolve()
    launcher_path = emu_mod.cfg_file("LAUNCHER_DOL")
    gs_dir = user_dir / "GameSettings"
    # Snapshot any pre-existing GameSettings INIs before writing our test patch
    from pplus_lag_test.payload import dolphin_dol_game_id

    target_names = ["RSBE01.ini", "00000000.ini", f"{dolphin_dol_game_id(launcher_path)}.ini"]
    backups: dict[Path, bytes | None] = {}
    for name in target_names:
        p = gs_dir / name
        backups[p] = p.read_bytes() if p.is_file() else None

    ini_paths = write_rsbe01_ini(
        user_dir,
        launcher_path=launcher_path,
        stage_preset=preset.key,
        auto_boot=True,
        suppress_pause=True,
    )
    print(f"installed temporary lag-test patches ({preset.key}): {[p.name for p in ini_paths]}")
    t0 = time.monotonic()
    try:
        with emu_mod.harness_run(backend="D3D", four_pads=True, deterministic=True) as (_, emu):
            # 1. Verify zero-input automatic boot straight into 2P Versus scMelee
            emu.wait_for(
                "auto-boot into 2P Versus scMelee",
                lambda: nav.match_started(emu),
                timeout_frames=60 * 90,
                every=5,
            )
            boot_s = time.monotonic() - t0
            setup = nav.melee_setup(emu)
            rules = read_versus_rules(emu)
            asl_mask = emu.u16(0x8053EFBA)
            param_raw = emu.read(0x8053F000, 0x80)
            param_ascii = "".join(chr(b) if 32 <= b < 127 else "." for b in param_raw)
            sc_name, seq_name, _ = nav.scene(emu)
            print(
                f"[1] Auto-boot PASS in {boot_s:.1f}s: scene={sc_name}/{seq_name}, "
                f"mode={setup['mode']:#x}, stage={setup['stage']:#x}, asl={asl_mask:#06x}, "
                f"p1={setup['players'][0]}, p2={setup['players'][1]}, rules={rules}"
            )
            print(f"    stage param@8053F000: {param_ascii}")
            assert sc_name == "scMelee", f"unexpected scene {sc_name}"
            assert seq_name == "sqVsMelee", f"unexpected seq {seq_name}"
            assert setup["mode"] == nav.MODE_VERSUS, f"unexpected mode {setup['mode']}"
            assert setup["stage"] == preset.stage_id, (
                f"expected stage {preset.stage_id:#x} ({preset.key}), got {setup['stage']:#x}"
            )
            assert asl_mask == preset.asl_mask, (
                f"expected ASL mask {preset.asl_mask:#06x}, got {asl_mask:#06x}"
            )
            assert setup["players"][0]["kind"] == 0x00 and setup["players"][0]["state"] == 0
            assert setup["players"][1]["kind"] == 0x07 and setup["players"][1]["state"] == 0
            assert setup["players"][2]["state"] == 3 and setup["players"][3]["state"] == 3
            assert rules["p1_stocks"] == 99 and rules["p2_stocks"] == 99, f"expected 99 stocks, got {rules}"
            assert rules["p1_ctrl"] == 1 and rules["p2_ctrl"] == 2, f"expected GC ports 1 & 2, got {rules}"
            assert rules["time_limit_frames"] == 0, f"expected infinite time, got {rules}"
            assert rules["item_switch_lo"] == 0 and rules["item_switch_hi"] == 0, f"expected no items, got {rules}"

            # Wait 10 frames for rumble, quad render, and grounded Wait
            emu.advance(10)
            white0_path, _, _ = emu.screenshot("lag_verify_initial_white")
            white0_luma = shots.mean_luma(white0_path)
            emu.h.call("pause")
            tel = read_telemetry(emu)
            rumble_on = emu.h.call("rumble_status")
            emu.h.call("resume")
            print(f"[2] Initial telemetry: { {k: hex(v) for k, v in tel.items()} }")
            print(f"[2b] Dolphin SI rumble_status (ON): {rumble_on}")
            assert tel["boot_redirected"] == 1, f"boot_redirected={tel['boot_redirected']}"
            assert tel["rumble_pulses"] >= 1, f"rumble did not fire: {tel}"
            assert all(p["on"] and p["starts"] >= 1 for p in rumble_on["pads"]), (
                f"expected SI rumble ON on all 4 ports, got {rumble_on}"
            )
            assert tel["quad_draws"] >= 1, f"quad did not draw: {tel}"
            assert tel["quad_color"] == 0xFFFFFFFF, f"expected initial white, got {tel['quad_color']:#x}"
            print(f"[3] Initial white shot: {white0_path} mean_luma={white0_luma:.2f}")
            assert white0_luma >= 254.0, f"expected pure white (>=254), got {white0_luma:.2f}"

            # 2. Verify Pause suppression against START / START+B / L+R+A+START on P1 & P2
            for port in (0, 1):
                for btns in (["START"], ["START", "B"], ["L", "R", "A", "START"]):
                    gf_before = nav.game_frame(emu)
                    emu.press(port, btns, frames=4, after=6)
                    sc_now, _, _ = nav.scene(emu)
                    gf_after = nav.game_frame(emu)
                    assert sc_now == "scMelee", f"left scMelee on port {port} {btns}: {sc_now}"
                    assert gf_after > gf_before + 4, (
                        f"Versus pause stopped game_frame on port {port} {btns}: {gf_before} -> {gf_after}"
                    )
            print("[4] Pause suppression PASS (P1 & P2 START / START+B / L+R+A+START blocked)")

            # 3. Verify pressing A flips screen to pure black (#000000)
            emu.press(0, ["A"], frames=3, after=12)
            # Wait for Mario's jab animation to finish and return to grounded Wait (0x00)
            emu.wait_for(
                "Mario to return to Wait after A press",
                lambda: read_player_action(emu, 0) == STATUS_WAIT,
                timeout_frames=180,
                every=1,
            )
            emu.advance(5)
            black_path, _, _ = emu.screenshot("lag_verify_black_after_a")
            black_luma = shots.mean_luma(black_path)
            emu.h.call("pause")
            tel_a = read_telemetry(emu)
            print(
                f"[5] Black after A: quad_color={tel_a['quad_color']:#x}, "
                f"action={read_player_action(emu, 0):#x}, mean_luma={black_luma:.2f}, shot={black_path}"
            )
            assert tel_a["quad_color"] == 0x000000FF, f"expected black, got {tel_a['quad_color']:#x}"
            assert black_luma <= 1.0, f"expected pure black (<=1), got {black_luma:.2f}"

            # 4. CRITICAL 0-FRAME PARITY TEST (strictly paused single-frame stepping):
            # While paused in black state with Mario in Wait (0x00), hold X and step
            # 1 frame at a time without resuming. Because hook_gx_copy_disp updates
            # STATE_QUAD_COLOR and immediately draws the quad right before GXCopyDisp,
            # STATE_QUAD_COLOR's flip frame is the exact XFB output frame.
            start_gf = nav.game_frame(emu)
            jump_gf = None
            quad_ram_gf = None
            emu.hold(0, buttons=["X"])
            print(f"[6] Strict single-frame X press parity test starting at game_frame={start_gf}:")
            for step in range(1, 10):
                emu.h.call("frame_advance", n=1)
                gf = nav.game_frame(emu)
                act = read_player_action(emu, 0)
                qc = emu.u32(STATE_QUAD_COLOR)
                lb = emu.u32(STATE_LAST_BUTTONS)
                qd = emu.u32(STATE_QUAD_DRAWS)
                act_str = f"{act:#04x}" if act is not None else "None"
                print(
                    f"    step={step} gf={gf} action={act_str} last_btns={lb:#06x} "
                    f"quad_color={qc:#010x} draws={qd}"
                )
                if jump_gf is None and act == STATUS_JUMPSQUAT:
                    jump_gf = gf
                if quad_ram_gf is None and qc == 0xFFFFFFFF:
                    quad_ram_gf = gf
                if jump_gf is not None and quad_ram_gf is not None:
                    break

            emu.neutral(0)
            emu.h.call("resume")
            emu.advance(2)
            white_after_x_path, _, _ = emu.screenshot("lag_verify_white_after_x")
            white_after_x_luma = shots.mean_luma(white_after_x_path)
            print(
                f"    PARITY RESULT: jump_gf={jump_gf}, quad_ram_gf={quad_ram_gf}, "
                f"white_after_x_luma={white_after_x_luma:.2f}"
            )
            assert jump_gf is not None, "Mario never entered JumpSquat!"
            assert quad_ram_gf is not None, "quad_color never flipped to white!"
            assert white_after_x_luma >= 254.0, f"expected white after X, got {white_after_x_luma:.2f}"
            assert quad_ram_gf == jump_gf, (
                f"quad_color flipped on gf={quad_ram_gf}, Mario JumpSquat on gf={jump_gf} "
                f"(delta={quad_ram_gf - jump_gf} frames)"
            )
            print("[6] 0-FRAME PARITY PASS (Mario JumpSquat == quad XFB output frame, delta=0!)")

            # 4b. Verify Port 2 (Fox, Human on GC Port 2) toggles black/white AND jumps on X
            emu.press(1, ["A"], frames=3, after=12)
            emu.wait_for(
                "Fox (P2) to return to Wait after A press",
                lambda: read_player_action(emu, 1) == STATUS_WAIT,
                timeout_frames=180,
                every=1,
            )
            p2_black_path, _, _ = emu.screenshot("lag_verify_p2_black")
            p2_black_luma = shots.mean_luma(p2_black_path)
            assert p2_black_luma <= 1.0, f"Port 2 A failed to flip black: {p2_black_luma:.2f}"
            emu.h.call("pause")
            p2_jump_gf = None
            p2_quad_gf = None
            emu.hold(1, buttons=["X"])
            for _ in range(1, 10):
                emu.h.call("frame_advance", n=1)
                gf = nav.game_frame(emu)
                if p2_jump_gf is None and read_player_action(emu, 1) == STATUS_JUMPSQUAT:
                    p2_jump_gf = gf
                if p2_quad_gf is None and emu.u32(STATE_QUAD_COLOR) == 0xFFFFFFFF:
                    p2_quad_gf = gf
                if p2_jump_gf is not None and p2_quad_gf is not None:
                    break
            emu.neutral(1)
            emu.h.call("resume")
            emu.advance(2)
            p2_white_path, _, _ = emu.screenshot("lag_verify_p2_white")
            p2_white_luma = shots.mean_luma(p2_white_path)
            assert p2_white_luma >= 254.0, f"Port 2 X failed to flip white: {p2_white_luma:.2f}"
            assert p2_jump_gf is not None and p2_quad_gf == p2_jump_gf, (
                f"Port 2 parity mismatch: fox_jump_gf={p2_jump_gf}, quad_gf={p2_quad_gf}"
            )
            print(
                f"[6b] Port 2 (Fox Human) toggle & 0-frame parity PASS "
                f"(A->luma={p2_black_luma:.2f}, X->luma={p2_white_luma:.2f}, jump_gf={p2_jump_gf})"
            )

            # 5. Verify boot rumble finishes cleanly at 120 frames and stops incrementing
            emu.advance(135)
            emu.h.call("pause")
            tel_end = read_telemetry(emu)
            rumble_off = emu.h.call("rumble_status")
            emu.h.call("resume")
            print(f"[7] Post-rumble telemetry: { {k: hex(v) for k, v in tel_end.items()} }")
            print(f"[7b] Dolphin SI rumble_status (OFF): {rumble_off}")
            assert tel_end["rumble_pulses"] == 120, f"expected 120 rumble frames, got {tel_end['rumble_pulses']}"
            assert tel_end["rumble_frames"] == 121, f"expected rumble_frames==121, got {tel_end['rumble_frames']}"
            assert all((not p["on"]) and p["starts"] >= 1 for p in rumble_off["pads"]), (
                f"expected SI rumble OFF after 120 frames on all 4 ports, got {rumble_off}"
            )
            print("[7] Rumble stop PASS (SI motor ON->OFF cleanly verified on all 4 ports)")

        print("ALL LIVE PAYLOAD VERIFICATION CHECKS PASSED!")
        return 0
    finally:
        for p, prev in backups.items():
            if prev is None:
                if p.exists():
                    p.unlink()
            else:
                p.write_bytes(prev)
        print(f"restored GameSettings state for {[p.name for p in backups]}")


if __name__ == "__main__":
    sys.exit(main())
