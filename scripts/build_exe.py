"""Build a standalone Windows GUI executable (dist/ProjectPlusLagTest.exe) via PyInstaller.

Bundles Python, pyusb, libusb-package (libusb-1.0.dll), and the local web GUI
assets into a single double-clickable ``--windowed`` executable with no console
window. Never embeds or redistributes any game files, ROMs, emulators, or
adapter firmware.

Usage:
    python scripts/build_exe.py
"""

from __future__ import annotations

import math
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Minimal stdlib RGBA PNG encoder for embedding multi-size frames in a Windows .ico."""
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        raw.extend(rgba[y * stride : (y + 1) * stride])

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), level=9))
        + _chunk(b"IEND", b"")
    )


def _render_icon_rgba(size: int) -> bytes:
    """Render a crisp dark-slate & cyan photodiode pulse icon at ``size x size``."""
    buf = bytearray(size * size * 4)
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    half = size / 2.0
    corner_r = size * 0.22
    outer_r = size * 0.34
    ring_w = max(1.4, size * 0.065)
    core_r = size * 0.13
    pulse_w = max(1.2, size * 0.055)

    for y in range(size):
        for x in range(size):
            # Rounded square SDF
            dx = abs(x - cx) - (half - corner_r - 0.5)
            dy = abs(y - cy) - (half - corner_r - 0.5)
            out_d = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - corner_r
            if out_d > 0.6:
                continue
            alpha = 255 if out_d < -0.6 else int(round(max(0.0, min(1.0, (0.6 - out_d) / 1.2)) * 255))

            # Dark slate background with subtle border
            r, g, b = (11, 18, 32)
            if out_d > -max(1.2, size * 0.045):
                r, g, b = (38, 56, 86)

            dist = math.hypot(x - cx, y - cy)
            # Outer cyan reticle ring
            if abs(dist - outer_r) <= ring_w / 2.0:
                r, g, b = (34, 211, 238)
            # Photodiode bright center dot
            elif dist <= core_r:
                r, g, b = (248, 250, 252)
            # Horizontal scanline pulse ticks left and right
            elif abs(y - cy) <= pulse_w / 2.0 and dist > outer_r + ring_w * 0.4 and abs(x - cx) <= size * 0.44:
                r, g, b = (56, 189, 248)

            idx = (y * size + x) * 4
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            buf[idx + 3] = alpha
    return bytes(buf)


def generate_ico(out_path: Path) -> Path:
    """Write a multi-resolution PNG-encoded Windows .ico file (16, 32, 48, 256 px)."""
    sizes = (16, 32, 48, 256)
    pngs = [_encode_png_rgba(s, s, _render_icon_rgba(s)) for s in sizes]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = bytearray()
    for s, blob in zip(sizes, pngs):
        dim = 0 if s >= 256 else s
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(blob), offset))
        offset += len(blob)
    out_path.write_bytes(header + bytes(entries) + b"".join(pngs))
    return out_path


def main() -> int:
    if os.name != "nt":
        print("error: scripts/build_exe.py is intended for Windows (.exe) packaging.", file=sys.stderr)
        return 2

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print(
            "error: PyInstaller is not installed in this Python environment.\n"
            f"Install it first: {sys.executable} -m pip install pyinstaller pyusb libusb-package",
            file=sys.stderr,
        )
        return 2

    build_dir = ROOT / "build"
    ico_path = generate_ico(build_dir / "pplus_lag_test.ico")
    static_dir = ROOT / "src" / "pplus_lag_test" / "static"
    entry_script = ROOT / "launch_gui.pyw"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "ProjectPlusLagTest",
        "--icon",
        str(ico_path),
        "--paths",
        str(ROOT / "src"),
        "--add-data",
        f"{static_dir}{os.pathsep}pplus_lag_test/static",
        "--collect-all",
        "libusb_package",
        "--hidden-import",
        "usb.backend.libusb1",
        "--hidden-import",
        "pplus_lag_test.gui",
        "--hidden-import",
        "pplus_lag_test.bench",
        "--hidden-import",
        "pplus_lag_test.runner",
        "--hidden-import",
        "pplus_lag_test.usb_protocol",
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(build_dir / "pyinstaller"),
        "--specpath",
        str(build_dir),
        str(entry_script),
    ]
    print("Building standalone Windows executable...")
    res = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if res.returncode != 0:
        return res.returncode

    exe_path = ROOT / "dist" / "ProjectPlusLagTest.exe"
    if not exe_path.is_file():
        print(f"error: expected executable not found at {exe_path}", file=sys.stderr)
        return 1
    size_mib = exe_path.stat().st_size / (1024.0 * 1024.0)
    print(f"\nBuilt standalone executable: {exe_path} ({size_mib:.1f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
