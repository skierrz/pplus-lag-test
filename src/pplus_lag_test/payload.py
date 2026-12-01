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

PATCH_NAME = "Project+ Lossless Adapter Lag Test"

# Verified entry offsets in PAYLOAD_WORDS (matching lag_test_payload.s)
HOOK_SET_NEXT_SEQ_ADDR = PAYLOAD_BASE + 0x0000
HOOK_SQTRAINING_STATE0_ADDR = PAYLOAD_BASE + 0x005C
HOOK_GX_COPY_DISP_ADDR = PAYLOAD_BASE + 0x00C8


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
        address=0x8002D640,
        new_word=encode_ppc_branch(0x8002D640, HOOK_SET_NEXT_SEQ_ADDR, link=False),
        original_word=0x9421FFE0,
        description="gfSceneManager::setNextSequence -> redirect sqBoot to sqTraining",
    ),
    HookPatch(
        address=0x806F15A4,
        new_word=encode_ppc_branch(0x806F15A4, HOOK_SQTRAINING_STATE0_ADDR, link=False),
        original_word=0x93CF0008,
        description="sqTraining::setNext state 0 -> skip CSS/SSS into Final Destination",
    ),
    HookPatch(
        address=0x80110310,
        new_word=0x38600000,  # li r3, 0
        original_word=0x3CA08046,
        description="Training pause input check -> return 0 (suppress pause)",
    ),
    HookPatch(
        address=0x80110314,
        new_word=0x4E800020,  # blr
        original_word=0x38A5D908,
        description="Training pause input check -> blr",
    ),
    HookPatch(
        address=0x80023FE0,
        new_word=encode_ppc_branch(0x80023FE0, HOOK_GX_COPY_DISP_ADDR, link=True),
        original_word=0x481CDD45,  # bl GXCopyDisp (0x801F1D24)
        description="fn_80023ECC before GXCopyDisp -> rumble handshake + white/black quad",
    ),
)

# Pre-assembled big-endian 32-bit words from ppc/lag_test_payload.s linked at 0x80003900
PAYLOAD_WORDS: tuple[int, ...] = (
    0x3D608000, 0x616B3F80, 0x818B0000, 0x2C0C0000, 0x40820044, 0x81830010, 0x2C0C0000, 0x41820038,
    0x818C0000, 0x2C0C0000, 0x4182002C, 0x800C0000, 0x3D807371, 0x618C426F, 0x7C006000, 0x40820018,
    0x38000001, 0x900B0000, 0x3C808000, 0x60843C88, 0x38A00000, 0x9421FFE0, 0x48029CEC, 0x807700E0,
    0x80630010, 0x38A00000, 0x98A300B8, 0x38A00000, 0x98A300B9, 0x98A300BD, 0x38A00001, 0x98A300BF,
    0x38A00007, 0x98A30114, 0x38A00001, 0x98A30115, 0x38A00000, 0x98A30119, 0x93CF0008, 0x91CF000C,
    0x9ACF0010, 0x7DE37B78, 0x38800002, 0x486EDF9D, 0x807700E0, 0x80630008, 0x38A00001, 0x98A3009F,
    0x3A000001, 0x486EDF60, 0x9421FF80, 0x7C0802A6, 0x90010084, 0x90610050, 0x90810054, 0x93810058,
    0x93A1005C, 0x93C10060, 0x93E10064, 0x3D60805A, 0x816B0060, 0x2C0B0000, 0x41820264, 0x818B0004,
    0x2C0C0000, 0x41820258, 0x816C0000, 0x2C0B0000, 0x4182024C, 0x800B0000, 0x3D807363, 0x618C4D65,
    0x7C006000, 0x40820238, 0x800B0004, 0x3D806C65, 0x618C6500, 0x7C006000, 0x40820224, 0x3D80805A,
    0x818C0060, 0x818C0004, 0x816C0054, 0x2C0B0000, 0x4182020C, 0x880B00DF, 0x2C000000, 0x41820200,
    0x3F808000, 0x639C3F80, 0x83FC0004, 0x281F0078, 0x41810060, 0x41820038, 0x381F0001, 0x901C0004,
    0x817C0014, 0x396B0001, 0x917C0014, 0x3BE00000, 0x7FE3FB78, 0x38800001, 0x4821280D, 0x3BFF0001,
    0x2C1F0004, 0x4180FFEC, 0x48000028, 0x381F0001, 0x901C0004, 0x3BE00000, 0x7FE3FB78, 0x38800000,
    0x482127E5, 0x3BFF0001, 0x2C1F0004, 0x4180FFEC, 0x3BA00000, 0x3BE00000, 0x3C60805A, 0x80630040,
    0x2C030000, 0x41820030, 0x7FE4FB78, 0x38A10008, 0x48027165, 0x88010040, 0x2C000000, 0x4082000C,
    0x80010008, 0x7FBD0378, 0x3BFF0001, 0x2C1F0002, 0x4180FFC8, 0x93BC0010, 0x83DC0008, 0x2C1E0000,
    0x40820008, 0x3BC0FFFF, 0x73A00400, 0x41820008, 0x3BC0FFFF, 0x73A00100, 0x41820008, 0x3BC000FF,
    0x93DC0008, 0x817C000C, 0x396B0001, 0x917C000C, 0x48016A71, 0x38600000, 0x38800007, 0x38A00001,
    0x481F0C15, 0x38600000, 0x38800001, 0x38A00000, 0x38C00000, 0x481F0B59, 0x38600001, 0x481F0BA1,
    0x38600001, 0x481F0BC5, 0x38600000, 0x481ED7E1, 0x4801702D, 0x38600000, 0x38800000, 0x38A00280,
    0x38C00210, 0x481F195D, 0x481EBF69, 0x38600009, 0x38800001, 0x481EB6CD, 0x3860000B, 0x38800001,
    0x481EB6C1, 0x38600001, 0x38800009, 0x38A00001, 0x38C00004, 0x38E00000, 0x481EBF6D, 0x38600001,
    0x3880000B, 0x38A00001, 0x38C00005, 0x38E00000, 0x481EBF55, 0x38600098, 0x38800001, 0x38A00004,
    0x481ED489, 0x3D80CC00, 0x618C8000, 0x3CA0C348, 0x3CC04452, 0x3CE0442A, 0x39000000, 0x90AC0000,
    0x90AC0000, 0x910C0000, 0x93CC0000, 0x90AC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x90CC0000,
    0x90AC0000, 0x910C0000, 0x93CC0000, 0x90CC0000, 0x90EC0000, 0x910C0000, 0x93CC0000, 0x80610050,
    0x80810054, 0x481EE0C1, 0x83E10064, 0x83C10060, 0x83A1005C, 0x83810058, 0x80010084, 0x7C0803A6,
    0x38210080, 0x4E800020, 0x73715472, 0x61696E69, 0x6E670000,
)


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
    words: Iterable[int] = PAYLOAD_WORDS,
    hooks: Iterable[HookPatch] = HOOK_PATCHES,
    *,
    auto_boot: bool = True,
    suppress_pause: bool = True,
) -> list[str]:
    """Generate Dolphin ``[OnFrame]`` lines for the P+ lag-test payload."""
    lines: list[str] = [f"${PATCH_NAME}"]
    for idx, word in enumerate(words):
        addr = PAYLOAD_BASE + idx * 4
        # Conditional on zeroed scratch MEM1 so each word writes once after boot
        lines.append(f"0x{addr:08X}:dword:0x{word:08X}:0x00000000")
    for hook in hooks:
        if not auto_boot and hook.address in (0x8002D640, 0x806F15A4):
            continue
        if not suppress_pause and hook.address in (0x80110310, 0x80110314):
            continue
        lines.append(
            f"0x{hook.address:08X}:dword:0x{hook.new_word:08X}:0x{hook.original_word:08X}"
        )
    return lines


def generate_rsbe01_ini(
    *,
    existing_ini: str = "",
    auto_boot: bool = True,
    suppress_pause: bool = True,
) -> str:
    """Return a complete ``RSBE01.ini`` merging the lag-test [OnFrame] patch cleanly.

    Preserves any unrelated sections or patches in ``existing_ini`` while
    replacing any prior ``$Project+ Lossless Adapter Lag Test`` block.
    """
    sections: list[tuple[str, list[str]]] = []
    cur_name: str | None = None
    cur_lines: list[str] = []
    for raw_line in existing_ini.splitlines():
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
    onframe_block = build_onframe_lines(auto_boot=auto_boot, suppress_pause=suppress_pause)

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
    auto_boot: bool = True,
    suppress_pause: bool = True,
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
            ini_path.read_text(encoding="utf-8", errors="replace") if ini_path.exists() else ""
        )
        ini_path.write_text(
            generate_rsbe01_ini(
                existing_ini=existing,
                auto_boot=auto_boot,
                suppress_pause=suppress_pause,
            ),
            encoding="utf-8",
            newline="\n",
        )
        written.append(ini_path)
    return written
