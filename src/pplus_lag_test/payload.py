"""Project+ 3.2.1 (RSBE01 rev 2) lag-test Dolphin [OnFrame] payload generator.

The PowerPC source lives in ``ppc/lag_test_payload.s`` and ``ppc/lag_test_payload.ld``.
The pre-assembled words below are embedded so end users do not need devkitPPC
installed to run a lag test; host tests verify that ``assemble_payload()``
reproduces ``PAYLOAD_WORDS`` byte-for-byte whenever devkitPPC is available.

All hook entries use Dolphin's conditional [OnFrame] syntax
(``0xADDR:dword:0xNEW:0xORIG``), so patches activate only on verified RSBE01
rev 2 code and never mutate the user's ``sd.raw``.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

PAYLOAD_BASE = 0x80003900
STATE_BASE = 0x80003F80

# Runtime telemetry offsets relative to STATE_BASE (0x80003F80)
STATE_BOOT_REDIRECTED = STATE_BASE + 0x00
STATE_RUMBLE_FRAMES = STATE_BASE + 0x04
STATE_QUAD_COLOR = STATE_BASE + 0x08
STATE_QUAD_DRAWS = STATE_BASE + 0x0C
STATE_LAST_BUTTONS = STATE_BASE + 0x10
STATE_RUMBLE_PULSES = STATE_BASE + 0x14
STATE_IN_MELEE_ACTIVE = STATE_BASE + 0x18

PATCH_NAME = "Project+ Lossless Adapter Lag Test"

# Verified entry offsets in PAYLOAD_WORDS (matching lag_test_payload.s)
HOOK_SET_NEXT_SEQ_ADDR = PAYLOAD_BASE + 0x0000
HOOK_SQVSMELEE_STATE15_ADDR = PAYLOAD_BASE + 0x005C
HOOK_IP_PAD_UPDATE_ADDR = PAYLOAD_BASE + 0x0174
HOOK_POST_RENDER_ADDR = PAYLOAD_BASE + 0x0254
HOOK_CAM_G3D_FOV_ADDR = PAYLOAD_BASE + 0x05AC
HOOK_CAM_GX_FOV_ADDR = PAYLOAD_BASE + 0x05E4

# Patchable instruction word indices in PAYLOAD_WORDS (verified against devkitPPC symbols)
ASL_MASK_WORD_INDEX = 53    # ori r5, r25, STAGE_ASL_DEFAULT (0x63250000 | asl_mask)
STAGE_ID_WORD_INDEX = 56    # li  r4, STAGE_DEFAULT          (0x38800000 | stage_id)

GCT_HEADER = b"\x00\xD0\xC0\xDE\x00\xD0\xC0\xDE"
GCT_FOOTER = b"\xF0\x00\x00\x00\x00\x00\x00\x00"
GCT_ENDIF_RESET = b"\xE0\x00\x00\x00\x80\x00\x80\x00"


@dataclass(frozen=True)
class StagePreset:
    """Selectable Project+ 3.2.1 stage + Alt Stage Loader (ASL) button mask preset."""

    key: str
    label: str
    stage_id: int
    asl_mask: int
    description: str


DEFAULT_STAGE_PRESET = "battlefield_duel_64"

STAGE_PRESETS: dict[str, StagePreset] = {
    "battlefield_duel_64": StagePreset(
        key="battlefield_duel_64",
        label="Battlefield Duel 64 (Default - Low Variance)",
        stage_id=0x01,
        asl_mask=0x4000,  # MR alt -> STGBATTLEFIELD_MR_BF_DUEL.pac (1,896 faces, static sky)
        description=(
            "Low-poly N64-style stage with static sky and zero hazards. Matches Melee "
            "Dream Land 64's minimal render jitter without Whispy wind."
        ),
    ),
    "training_greenscreen": StagePreset(
        key="training_greenscreen",
        label="Training Greenscreen (Absolute Min Render)",
        stage_id=0x37,
        asl_mask=0x8000,  # ML alt -> STGTRAININGROOM_ML_GREENSCREEN.pac (1,364 faces, 1 obj/shader)
        description=(
            "Minimal 1-object / 1-shader stage in Project+ 3.2.1. Best for isolating "
            "pure hardware and display floor latency with near-zero GPU variance."
        ),
    ),
    "dream_land_64": StagePreset(
        key="dream_land_64",
        label="Dream Land 64 (N64 Classic)",
        stage_id=0x2D,
        asl_mask=0x4000,  # MR alt -> STGDREAMLAND_MR_DL_64.pac
        description="N64 Dream Land alt in Project+ 3.2.1 (low geometry, includes Whispy animations).",
    ),
    "fd_64": StagePreset(
        key="fd_64",
        label="Final Destination 64 (Low Poly FD)",
        stage_id=0x02,
        asl_mask=0x8000,  # ML alt -> STGFINAL_ML_FD_64.pac
        description="Low-poly 64-style Final Destination alt without animated HD background.",
    ),
    "final_destination": StagePreset(
        key="final_destination",
        label="Final Destination (HD Tournament)",
        stage_id=0x02,
        asl_mask=0x0000,
        description="Standard HD Project+ Final Destination (heavier GPU load and higher frame-time variance).",
    ),
    "pokemon_stadium_2": StagePreset(
        key="pokemon_stadium_2",
        label="Pokemon Stadium 2 (HD Tournament)",
        stage_id=0x2E,
        asl_mask=0x0000,
        description="Standard HD Project+ Pokemon Stadium 2 (realistic tournament stage load).",
    ),
    "dream_land_hd": StagePreset(
        key="dream_land_hd",
        label="Dream Land HD (HD Tournament)",
        stage_id=0x2D,
        asl_mask=0x0000,
        description="Standard HD Project+ Dream Land (heavy shader/animation load).",
    ),
}


def resolve_stage_preset(preset_key: str | None) -> StagePreset:
    """Resolve a stage preset key (case-insensitive) or raise ValueError."""
    key = (preset_key or DEFAULT_STAGE_PRESET).strip().lower()
    if key not in STAGE_PRESETS:
        valid = ", ".join(STAGE_PRESETS)
        raise ValueError(f"Unknown stage preset {preset_key!r}. Valid presets: {valid}")
    return STAGE_PRESETS[key]


def encode_ppc_branch(src_addr: int, dst_addr: int, *, link: bool = False) -> int:
    """Encode an unconditional PowerPC relative branch (b / bl)."""
    delta = dst_addr - src_addr
    if delta % 4 != 0:
        raise ValueError(f"branch offset not 4-byte aligned: {delta:#x}")
    if not (-0x02000000 <= delta <= 0x01FFFFFC):
        raise ValueError(f"branch target out of +/-32 MiB range: {delta:#x}")
    return 0x48000000 | (delta & 0x03FFFFFC) | (1 if link else 0)


@dataclass(frozen=True)
class HookPatch:
    """Single conditional 32-bit patch applied at a verified RSBE01 rev 2 address."""

    address: int
    new_word: int
    original_word: int
    description: str


HOOK_PATCHES: tuple[HookPatch, ...] = (
    HookPatch(
        address=0x8002D644,
        new_word=encode_ppc_branch(0x8002D644, HOOK_SET_NEXT_SEQ_ADDR, link=False),
        original_word=0x7C0802A6,  # mflr r0 (+4 past prologue, Syringe-hook safe)
        description="gfSceneManager::setNextSequence+4 -> redirect sqBoot to sqVsMelee",
    ),
    HookPatch(
        address=0x806DCE28,
        new_word=encode_ppc_branch(0x806DCE28, HOOK_SQVSMELEE_STATE15_ADDR, link=False),
        original_word=0x93AF0008,
        description="sqVsMelee::setNext state 15 -> skip CSS/SSS into 2P 99-stock infinite-time stage",
    ),
    HookPatch(
        address=0x80110310,
        new_word=0x38600000,  # li r3, 0
        original_word=0x3CA08046,
        description="scMelee pause input check -> return 0 (suppress pause)",
    ),
    HookPatch(
        address=0x80110314,
        new_word=0x4E800020,  # blr
        original_word=0x38A5D908,
        description="scMelee pause input check -> blr",
    ),
    HookPatch(
        address=0x800176A4,
        new_word=encode_ppc_branch(0x800176A4, HOOK_IP_PAD_UPDATE_ADDR, link=True),
        original_word=0x48033349,  # bl ipPad::update (0x8004A9EC) in gfApplication::update
        description="gfApplication::update after ipPad::update -> synchronously latch ports 0..3 color for frame F",
    ),
    HookPatch(
        address=0x800179B4,
        new_word=encode_ppc_branch(0x800179B4, HOOK_POST_RENDER_ADDR, link=True),
        original_word=0x4801FB29,  # bl fn_800374DC (gfHomeMenu::render) at end of renderNormal
        description="renderNormal end -> boot rumble + draw frame F white/black background into EFB",
    ),
    HookPatch(
        address=0x80019438,
        new_word=encode_ppc_branch(0x80019438, HOOK_CAM_G3D_FOV_ADDR, link=False),
        original_word=0xEC200072,  # fmuls f1, f0, f1 in gfCamera::setG3DCamera
        description="gfCamera::setG3DCamera -> widen Camera 0 FOV to 80 deg (zoom out stage, keep draw calls)",
    ),
    HookPatch(
        address=0x80018E80,
        new_word=encode_ppc_branch(0x80018E80, HOOK_CAM_GX_FOV_ADDR, link=False),
        original_word=0xEC210032,  # fmuls f1, f1, f0 in gfCamera::setGX
        description="gfCamera::setGX -> keep direct-GX Camera 0 FOV aligned at 80 deg",
    ),
)

# Pre-assembled big-endian 32-bit words from ppc/lag_test_payload.s linked at 0x80003900
PAYLOAD_WORDS: tuple[int, ...] = (
    0x3D608000, 0x616B3F80, 0x818B0000, 0x2C0C0000, 0x40820044, 0x81830010, 0x2C0C0000, 0x41820038,
    0x818C0000, 0x2C0C0000, 0x4182002C, 0x800C0000, 0x3D807371, 0x618C426F, 0x7C006000, 0x40820018,
    0x38000001, 0x900B0000, 0x3C808000, 0x60843F1C, 0x38A00000, 0x7C0802A6, 0x48029CF0, 0x480496B5,
    0x807600E0, 0x80830010, 0x38A00000, 0x98A400B8, 0x9B2400B9, 0x9B2400BD, 0x38A00001, 0x98A400BF,
    0x38A00007, 0x98A40114, 0x9B240115, 0x9B240119, 0x38A00002, 0x98A4011B, 0x8083001C, 0x38A00001,
    0x98A40002, 0x38A00063, 0x98A40004, 0x9B240005, 0x38A0000A, 0x98A40006, 0x9B240008, 0x38A00001,
    0x98A40009, 0x9B24000A, 0x4804AC05, 0x9B230000, 0x3D60800C, 0x63254000, 0xB0AB9EA2, 0x7DE37B78,
    0x38800001, 0x486D94B1, 0x91CF0008, 0x3A000001, 0x486D9480, 0x38600000, 0x3D60805A, 0x816B0060,
    0x2C0B0000, 0x4D820020, 0x818B0004, 0x2C0C0000, 0x4D820020, 0x816C0000, 0x2C0B0000, 0x4D820020,
    0x800B0000, 0x3D807363, 0x618C4D65, 0x7C006000, 0x4C820020, 0x800B0004, 0x3D806C65, 0x618C6500,
    0x7C006000, 0x4C820020, 0x3D80805A, 0x818C0060, 0x818C0004, 0x816C0054, 0x2C0B0000, 0x4D820020,
    0x880B00DF, 0x2C000000, 0x4D820020, 0x38600001, 0x4E800020, 0x9421FF90, 0x7C0802A6, 0x90010074,
    0x93810054, 0x93A10058, 0x93C1005C, 0x93E10060, 0x48046F5D, 0x90610050, 0x2C030000, 0x41820094,
    0x3F808000, 0x639C3F80, 0x4BFFFF4D, 0x907C0018, 0x2C030000, 0x4182007C, 0x3BA00000, 0x3BE00000,
    0x3C60805A, 0x80630040, 0x2C030000, 0x41820030, 0x7FE4FB78, 0x38A10008, 0x4802717D, 0x88010040,
    0x2C000000, 0x4082000C, 0x80010008, 0x7FBD0378, 0x3BFF0001, 0x2C1F0004, 0x4180FFC8, 0x93BC0010,
    0x83DC0008, 0x2C1E0000, 0x40820008, 0x3BC0FFFF, 0x73A00400, 0x4182000C, 0x3BC0FFFF, 0x48000010,
    0x73A00100, 0x41820008, 0x3BC000FF, 0x93DC0008, 0x80610050, 0x83E10060, 0x83C1005C, 0x83A10058,
    0x83810054, 0x80010074, 0x7C0803A6, 0x38210070, 0x4E800020, 0x9421FFD0, 0x7C0802A6, 0x90010034,
    0x93810010, 0x93A10014, 0x93C10018, 0x93E1001C, 0x4803396D, 0x3F808000, 0x639C3F80, 0x4BFFFE79,
    0x907C0018, 0x2C030000, 0x41820304, 0x83BC0010, 0x83FC0004, 0x281F0258, 0x41810070, 0x41820048,
    0x281F001E, 0x4180000C, 0x2C1D0000, 0x40820038, 0x381F0001, 0x901C0004, 0x817C0014, 0x396B0001,
    0x917C0014, 0x3BE00000, 0x7FE3FB78, 0x38800001, 0x482126D5, 0x3BFF0001, 0x2C1F0004, 0x4180FFEC,
    0x48000028, 0x38000259, 0x901C0004, 0x3BE00000, 0x7FE3FB78, 0x38800000, 0x482126AD, 0x3BFF0001,
    0x2C1F0004, 0x4180FFEC, 0x83DC0008, 0x2C1E0000, 0x4082000C, 0x3BC0FFFF, 0x93DC0008, 0x817C000C,
    0x396B0001, 0x917C000C, 0x48016999, 0x38600000, 0x38800001, 0x38A00000, 0x38C00000, 0x481F0A91,
    0x38600001, 0x481F0AD9, 0x38600001, 0x481F0AFD, 0x38600000, 0x481ED719, 0x48016F65, 0x38600000,
    0x38800000, 0x38A00280, 0x38C00210, 0x481F1895, 0x481EBEA1, 0x38600009, 0x38800001, 0x481EB605,
    0x3860000B, 0x38800001, 0x481EB5F9, 0x38600001, 0x38800009, 0x38A00001, 0x38C00004, 0x38E00000,
    0x481EBEA5, 0x38600001, 0x3880000B, 0x38A00001, 0x38C00005, 0x38E00000, 0x481EBE8D, 0x38600001,
    0x38800001, 0x38A00000, 0x481F0AAD, 0x38600098, 0x38800001, 0x38A00004, 0x481ED3B1, 0x3D80CC00,
    0x618C8000, 0x38A00000, 0x3CC04420, 0x3CE043F0, 0x3D00C769, 0x61089800, 0x90AC0000, 0x90AC0000,
    0x910C0000, 0x93CC0000, 0x90AC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x90AC0000,
    0x910C0000, 0x93CC0000, 0x90CC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x38600000, 0x38800007,
    0x38A00001, 0x481F0A31, 0x38600080, 0x38800001, 0x38A00010, 0x481ED335, 0x3D80CC00, 0x618C8000,
    0x3D00C000, 0x39200000, 0x3CC04316, 0x3CE043F0, 0x912C0000, 0x912C0000, 0x910C0000, 0x93CC0000,
    0x90CC0000, 0x912C0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x90EC0000, 0x910C0000, 0x93CC0000,
    0x912C0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x3CA043F5, 0x3CC04420, 0x90AC0000, 0x912C0000,
    0x910C0000, 0x93CC0000, 0x90CC0000, 0x912C0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x90EC0000,
    0x910C0000, 0x93CC0000, 0x90AC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x3CA04316, 0x3CC043F5,
    0x3CE04308, 0x90AC0000, 0x912C0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x912C0000, 0x910C0000,
    0x93CC0000, 0x90CC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x90AC0000, 0x90EC0000, 0x910C0000,
    0x93CC0000, 0x3D2043D4, 0x3CE043F0, 0x90AC0000, 0x912C0000, 0x910C0000, 0x93CC0000, 0x90CC0000,
    0x912C0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x90AC0000,
    0x90EC0000, 0x910C0000, 0x93CC0000, 0x83E1001C, 0x83C10018, 0x83A10014, 0x83810010, 0x80010034,
    0x7C0803A6, 0x38210030, 0x4E800020, 0xEC200072, 0x3D608000, 0x616B3F80, 0x800B0018, 0x2C000000,
    0x41820020, 0x801E00E0, 0x3D8047C3, 0x7C006040, 0x41800010, 0x3C0042A0, 0x900B001C, 0xC02B001C,
    0x4801555C, 0xEC210032, 0x3D608000, 0x616B3F80, 0x800B0018, 0x2C000000, 0x41820020, 0x3D80805A,
    0x818CFFC0, 0x7C1F6000, 0x40820010, 0x3C0042A0, 0x900B001C, 0xC02B001C, 0x48014F6C, 0x73715673,
    0x4D656C65, 0x65000000,
)


def payload_words_for_stage(
    stage_preset: str = DEFAULT_STAGE_PRESET,
    *,
    base_words: Iterable[int] = PAYLOAD_WORDS,
) -> tuple[int, ...]:
    """Return payload words patched with the selected stage ID and P+ ASL mask."""
    preset = resolve_stage_preset(stage_preset)
    if not (0 <= preset.stage_id <= 0x7FFF):
        raise ValueError(f"stage_id out of signed 16-bit range: {preset.stage_id:#x}")
    if not (0 <= preset.asl_mask <= 0xFFFF):
        raise ValueError(f"asl_mask out of unsigned 16-bit range: {preset.asl_mask:#x}")
    words = list(base_words)
    min_len = max(ASL_MASK_WORD_INDEX, STAGE_ID_WORD_INDEX) + 1
    if len(words) < min_len:
        raise ValueError(f"base_words too short ({len(words)} words; expected >= {min_len})")
    if (words[ASL_MASK_WORD_INDEX] & 0xFFFF0000) != 0x63250000:
        raise ValueError(
            f"Unexpected instruction at ASL_MASK_WORD_INDEX ({ASL_MASK_WORD_INDEX}): "
            f"{words[ASL_MASK_WORD_INDEX]:#010x}"
        )
    if (words[STAGE_ID_WORD_INDEX] & 0xFFFF0000) != 0x38800000:
        raise ValueError(
            f"Unexpected instruction at STAGE_ID_WORD_INDEX ({STAGE_ID_WORD_INDEX}): "
            f"{words[STAGE_ID_WORD_INDEX]:#010x}"
        )
    words[ASL_MASK_WORD_INDEX] = 0x63250000 | (preset.asl_mask & 0xFFFF)
    words[STAGE_ID_WORD_INDEX] = 0x38800000 | (preset.stage_id & 0x7FFF)
    return tuple(words)


def find_devkitppc_bin() -> Path | None:
    """Locate devkitPPC's bin directory if installed on this machine."""
    for env_var in ("DEVKITPPC",):
        root = os.environ.get(env_var)
        if root:
            cand = Path(root) / "bin"
            if (cand / "powerpc-eabi-as").exists() or (cand / "powerpc-eabi-as.exe").exists():
                return cand
    as_path = shutil.which("powerpc-eabi-as")
    if as_path:
        return Path(as_path).parent
    for default in (Path(r"C:\devkitPro\devkitPPC\bin"), Path("/opt/devkitpro/devkitPPC/bin")):
        if (default / "powerpc-eabi-as").exists() or (default / "powerpc-eabi-as.exe").exists():
            return default
    return None


def assemble_payload(
    devkit_bin: Path | None = None,
) -> tuple[tuple[int, ...], dict[str, int]]:
    """Assemble ``ppc/lag_test_payload.s`` via devkitPPC and return (words, symbols)."""
    bin_dir = devkit_bin or find_devkitppc_bin()
    if bin_dir is None:
        raise FileNotFoundError("devkitPPC toolchain (powerpc-eabi-as/ld/objcopy) not found")
    ext = ".exe" if os.name == "nt" else ""
    ppc_dir = Path(__file__).resolve().parent / "ppc"
    src = ppc_dir / "lag_test_payload.s"
    ld_script = ppc_dir / "lag_test_payload.ld"

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        obj = td_path / "payload.o"
        elf = td_path / "payload.elf"
        binf = td_path / "payload.bin"
        subprocess.check_call(
            [str(bin_dir / f"powerpc-eabi-as{ext}"), "-mregnames", "-mgekko", "-o", str(obj), str(src)]
        )
        subprocess.check_call(
            [str(bin_dir / f"powerpc-eabi-ld{ext}"), "-T", str(ld_script), "-o", str(elf), str(obj)]
        )
        subprocess.check_call(
            [str(bin_dir / f"powerpc-eabi-objcopy{ext}"), "-O", "binary", str(elf), str(binf)]
        )
        nm_out = subprocess.check_output(
            [str(bin_dir / f"powerpc-eabi-nm{ext}"), "-n", str(elf)],
            text=True,
        )
        symbols: dict[str, int] = {}
        for line in nm_out.splitlines():
            parts = line.split()
            if len(parts) == 3:
                symbols[parts[2]] = int(parts[0], 16)
        raw = binf.read_bytes()
    if len(raw) % 4 != 0:
        raise ValueError(f"assembled payload length {len(raw)} is not 4-byte aligned")
    if PAYLOAD_BASE + len(raw) > STATE_BASE:
        raise ValueError(
            f"assembled payload overflows state block: end={PAYLOAD_BASE + len(raw):#x} > {STATE_BASE:#x}"
        )
    words = struct.unpack(f">{len(raw) // 4}I", raw)
    return words, symbols


def build_onframe_lines(
    words: Iterable[int] | None = None,
    hooks: Iterable[HookPatch] = HOOK_PATCHES,
    *,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    enable_gx_quad: bool = True,
) -> list[str]:
    """Generate Dolphin ``[OnFrame]`` lines for the P+ lag-test payload."""
    active_words = (
        payload_words_for_stage(stage_preset) if words is None else tuple(words)
    )
    lines: list[str] = [f"${PATCH_NAME}"]
    for idx, word in enumerate(active_words):
        addr = PAYLOAD_BASE + idx * 4
        # Conditional on zeroed scratch MEM1 so each word writes once after boot
        lines.append(f"0x{addr:08X}:dword:0x{word:08X}:0x00000000")
    for hook in hooks:
        if not auto_boot and hook.address in (0x8002D644, 0x806DCE28):
            continue
        if not suppress_pause and hook.address in (0x80110310, 0x80110314):
            continue
        if not enable_gx_quad and hook.address in (0x800176A4, 0x800179B4, 0x80019438, 0x80018E80):
            continue
        lines.append(
            f"0x{hook.address:08X}:dword:0x{hook.new_word:08X}:0x{hook.original_word:08X}"
        )
    return lines


def build_gecko_code_bytes(
    words: Iterable[int] | None = None,
    hooks: Iterable[HookPatch] = HOOK_PATCHES,
    *,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    enable_gx_quad: bool = True,
) -> bytes:
    """Build conditional Wii Gecko binary code lines (without GCT header/footer).

    Used to inject the exact same RSBE01 rev 2 payload into EmissaryRecomp's
    isolated ``UserData/Codes/RSBE01.gct`` (which executes the standard PowerPC
    Gecko code handler on every frame via hooktype 7).
    """
    active_words = (
        payload_words_for_stage(stage_preset) if words is None else tuple(words)
    )
    if not active_words:
        raise ValueError("Gecko payload words must not be empty")
    payload_bytes = b"".join(struct.pack(">I", w & 0xFFFFFFFF) for w in active_words)
    payload_len = len(payload_bytes)
    if PAYLOAD_BASE + payload_len > STATE_BASE:
        raise ValueError(
            f"Gecko payload overflows state block: end={PAYLOAD_BASE + payload_len:#x} > {STATE_BASE:#x}"
        )
    pad_len = (-payload_len) % 8
    padded_payload = payload_bytes + (b"\x00" * pad_len)

    if not (0x80000000 <= PAYLOAD_BASE < 0x81000000) or (PAYLOAD_BASE & 3):
        raise ValueError(f"PAYLOAD_BASE not valid 32-bit aligned MEM1 address: {PAYLOAD_BASE:#x}")
    base_off = PAYLOAD_BASE - 0x80000000

    out = bytearray()
    # Reset base address / pointer to 0x80000000 before our codes
    out.extend(GCT_ENDIF_RESET)
    # 20XXXXXX 00000000: if *(u32*)(0x80000000 + XXXXXX) == 0 -> write payload once
    out.extend(struct.pack(">II", 0x20000000 | base_off, 0x00000000))
    # 06XXXXXX NNNNNNNN: string write N bytes starting at 0x80000000 + XXXXXX
    out.extend(struct.pack(">II", 0x06000000 | base_off, payload_len))
    out.extend(padded_payload)
    out.extend(GCT_ENDIF_RESET)

    for hook in hooks:
        if not auto_boot and hook.address in (0x8002D644, 0x806DCE28):
            continue
        if not suppress_pause and hook.address in (0x80110310, 0x80110314):
            continue
        if not enable_gx_quad and hook.address in (0x800176A4, 0x800179B4, 0x80019438, 0x80018E80):
            continue
        if not (0x80000000 <= hook.address < 0x81000000) or (hook.address & 3):
            raise ValueError(f"Hook address not valid 32-bit aligned MEM1 address: {hook.address:#x}")
        off = hook.address - 0x80000000
        # 20XXXXXX ORIGWORD; 04XXXXXX NEWWORD; E0000000 80008000
        out.extend(struct.pack(">II", 0x20000000 | off, hook.original_word & 0xFFFFFFFF))
        out.extend(struct.pack(">II", 0x04000000 | off, hook.new_word & 0xFFFFFFFF))
        out.extend(GCT_ENDIF_RESET)
    return bytes(out)


def find_gct_footer_offset(base_gct: bytes) -> int:
    """Walk a Wii Gecko ``.gct`` code stream and return the byte offset of its ``F0000000 00000000`` footer.

    Respects multi-line Gecko code types (``06``/``16`` string writes, ``08``/``18``
    serial writes, ``C0``/``C2``/``D2`` ASM blocks, ``6620NNNN`` GCTRealMate inline
    data skips, and ``F6`` search patterns) so an ``F0000000 00000000`` constant
    embedded inside a code payload is never mistaken for the end-of-list footer.
    """
    if len(base_gct) < 16 or len(base_gct) % 8 != 0:
        raise ValueError(f"Invalid GCT size ({len(base_gct)} bytes; expected >=16 and multiple of 8)")
    if not base_gct.startswith(GCT_HEADER):
        raise ValueError("Invalid GCT header (expected 00D0C0DE 00D0C0DE)")

    pos = 8
    total = len(base_gct)
    while pos < total:
        w0, w1 = struct.unpack_from(">II", base_gct, pos)
        if w0 == 0xF0000000 and w1 == 0x00000000:
            return pos
        b0 = (w0 >> 24) & 0xFF
        if b0 in (0x06, 0x07, 0x16, 0x17):
            lines = 1 + ((w1 + 7) // 8)
        elif b0 in (0x08, 0x09, 0x18, 0x19):
            lines = 2
        elif b0 in (0xC0, 0xC1, 0xC2, 0xC3, 0xD2, 0xD3):
            lines = 1 + w1
        elif b0 in (0x66, 0x67):
            # 6620NNNN: unconditional forward goto used by GCTRealMate to skip inline data blobs
            sub = (w0 >> 16) & 0xFF
            off = w0 & 0xFFFF
            lines = (1 + off) if (sub == 0x20 and off < 0x8000) else 1
        elif b0 in (0xF6, 0xF7):
            lines = 1 + (w0 & 0xFF)
        else:
            lines = 1
        next_pos = pos + lines * 8
        if next_pos > total:
            raise ValueError(
                f"Malformed GCT: code at offset {pos:#x} ({w0:#010x} {w1:#010x}) "
                f"overruns file size ({next_pos} > {total})"
            )
        pos = next_pos
    raise ValueError("Invalid GCT file (missing F0000000 00000000 footer)")


def patch_gct_bytes(
    base_gct: bytes,
    *,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    enable_gx_quad: bool = True,
    max_gct_bytes: int | None = None,
) -> bytes:
    """Append the lag-test Gecko codes right before the GCT ``F0000000 00000000`` footer."""
    footer_pos = find_gct_footer_offset(base_gct)

    injected = build_gecko_code_bytes(
        stage_preset=stage_preset,
        auto_boot=auto_boot,
        suppress_pause=suppress_pause,
        enable_gx_quad=enable_gx_quad,
    )
    patched = base_gct[:footer_pos] + injected + GCT_FOOTER
    if max_gct_bytes is not None and len(patched) > max_gct_bytes:
        raise ValueError(
            f"Patched GCT ({len(patched)} bytes) exceeds codelist limit ({max_gct_bytes} bytes)"
        )
    return patched


def parse_gecko_codelist_limit(gc_txt: str) -> int | None:
    """Parse ``codeliststart`` and ``codelistend`` from Project+ ``gc.txt`` -> byte capacity."""
    text = gc_txt.lstrip("\ufeff")
    sections: list[tuple[str, int | None, int | None]] = []
    cur_header = ""
    cur_start: int | None = None
    cur_end: int | None = None

    def _flush() -> None:
        if cur_header or cur_start is not None or cur_end is not None:
            sections.append((cur_header, cur_start, cur_end))

    for raw_line in text.splitlines():
        line = re.split(r"[#;]", raw_line, maxsplit=1)[0].strip()
        if not line:
            continue
        if line.endswith(":") and "=" not in line:
            _flush()
            cur_header = line[:-1].strip().upper()
            cur_start = None
            cur_end = None
            continue
        m_start = re.match(r"^codeliststart\s*=\s*(?:0x)?([0-9A-Fa-f]+)$", line, re.IGNORECASE)
        if m_start:
            cur_start = int(m_start.group(1), 16)
            continue
        m_end = re.match(r"^codelistend\s*=\s*(?:0x)?([0-9A-Fa-f]+)$", line, re.IGNORECASE)
        if m_end:
            cur_end = int(m_end.group(1), 16)
    _flush()

    # Prefer RSBE section if multiple game headers exist; otherwise first valid section
    for hdr, start, end in sections:
        if hdr.startswith("RSBE") and start is not None and end is not None and end > start:
            return end - start
    for _, start, end in sections:
        if start is not None and end is not None and end > start:
            return end - start
    return None


def generate_rsbe01_ini(
    *,
    existing_ini: str = "",
    stage_preset: str = DEFAULT_STAGE_PRESET,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    enable_gx_quad: bool = True,
) -> str:
    """Return a complete ``RSBE01.ini`` merging the lag-test [OnFrame] patch cleanly.

    Preserves any unrelated sections or patches in ``existing_ini`` while
    replacing any prior ``$Project+ Lossless Adapter Lag Test`` block.
    """
    sections: list[tuple[str, list[str]]] = []
    cur_name: str | None = None
    cur_lines: list[str] = []
    for raw_line in existing_ini.lstrip("\ufeff").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if cur_name is not None:
                sections.append((cur_name, cur_lines))
            cur_name = stripped[1:-1]
            cur_lines = []
        else:
            if cur_name is None and not stripped:
                continue
            if cur_name is None:
                cur_name = ""
            cur_lines.append(raw_line)
    if cur_name is not None:
        sections.append((cur_name, cur_lines))

    patch_header = f"${PATCH_NAME}"
    onframe_block = build_onframe_lines(
        stage_preset=stage_preset,
        auto_boot=auto_boot,
        suppress_pause=suppress_pause,
        enable_gx_quad=enable_gx_quad,
    )

    def strip_existing_patch(lines: list[str]) -> list[str]:
        out: list[str] = []
        skipping = False
        for ln in lines:
            st = ln.strip()
            if st.startswith("$"):
                skipping = st == patch_header
                if skipping:
                    continue
            elif skipping:
                continue
            out.append(ln)
        return out

    found_onframe = False
    found_enabled = False
    new_sections: list[tuple[str, list[str]]] = []
    for sec_name, sec_lines in sections:
        if sec_name == "OnFrame":
            cleaned = strip_existing_patch(sec_lines)
            cleaned.extend(onframe_block)
            new_sections.append((sec_name, cleaned))
            found_onframe = True
        elif sec_name == "OnFrame_Enabled":
            cleaned = [ln for ln in sec_lines if ln.strip() != patch_header]
            cleaned.append(patch_header)
            new_sections.append((sec_name, cleaned))
            found_enabled = True
        elif sec_name == "OnFrame_Disabled":
            cleaned = [ln for ln in sec_lines if ln.strip() != patch_header]
            new_sections.append((sec_name, cleaned))
        else:
            new_sections.append((sec_name, sec_lines))

    if not found_onframe:
        new_sections.append(("OnFrame", onframe_block))
    if not found_enabled:
        new_sections.append(("OnFrame_Enabled", [patch_header]))

    out_lines: list[str] = []
    for sec_name, sec_lines in new_sections:
        if sec_name:
            out_lines.append(f"[{sec_name}]")
        out_lines.extend(sec_lines)
        out_lines.append("")
    return "\n".join(out_lines).rstrip() + "\n"


def dolphin_dol_game_id(launcher_path: Path | str) -> str:
    """Return Dolphin's synthetic GameSettings ID for a booted .dol/.elf file.

    Matches ``SConfig::MakeGameID`` in modern Dolphin / Brawl Online Dolphin
    (``"ID-" + stem``). Splits on both ``/`` and ``\\`` so Windows paths work
    identically on POSIX hosts.
    """
    parts = re.split(r"[/\\]", str(launcher_path))
    name = parts[-1] if parts else str(launcher_path)
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return f"ID-{stem}"


def write_rsbe01_ini(
    user_dir: Path | str,
    *,
    launcher_path: Path | str | None = None,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    enable_gx_quad: bool = True,
) -> list[Path]:
    """Write lag-test GameSettings INI files into ``<user_dir>/GameSettings/``.

    Writes ``RSBE01.ini`` (direct disc / ES boot), ``00000000.ini`` (legacy
    Dolphin DOL boot), and ``ID-<launcher_stem>.ini`` when ``launcher_path`` is
    given (modern Dolphin / Brawl Online DOL boot, where PatchEngine reloads
    on DOL boot and stays active after the launcher chains into RSBE01).
    """
    gs_dir = Path(user_dir) / "GameSettings"
    gs_dir.mkdir(parents=True, exist_ok=True)
    filenames = ["RSBE01.ini", "00000000.ini"]
    if launcher_path is not None:
        dol_ini = f"{dolphin_dol_game_id(launcher_path)}.ini"
        if dol_ini not in filenames:
            filenames.append(dol_ini)

    written: list[Path] = []
    for fname in filenames:
        ini_path = gs_dir / fname
        existing = (
            ini_path.read_text(encoding="utf-8-sig", errors="replace") if ini_path.exists() else ""
        )
        ini_path.write_text(
            generate_rsbe01_ini(
                existing_ini=existing,
                stage_preset=stage_preset,
                auto_boot=auto_boot,
                suppress_pause=suppress_pause,
                enable_gx_quad=enable_gx_quad,
            ),
            encoding="utf-8",
            newline="\n",
        )
        written.append(ini_path)
    return written
