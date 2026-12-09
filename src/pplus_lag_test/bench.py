"""Automated software benchmarking and PresentMon ETW telemetry for Project+.

Provides two zero-photodiode instrumentation engines using only the Python
standard library (plus optional Intel PresentMon CLI when available):

1. ``PresentMonRecorder``: Optional read-only Windows ETW observer that attaches
   to any launched emulator PID (during either a live Lossless Adapter photodiode
   run OR an automated software benchmark) to capture kernel-level frame pacing
   (``MsBetweenPresents``, 1% / 0.1% lows, stutter spikes), GPU render time
   (``MsUntilRenderComplete`` / ``GPUBusy``), present stall (``MsInPresentAPI``),
   present-to-flip display queue latency (``MsUntilDisplayed`` / ``DisplayLatency``),
   and Windows flip model (``PresentMode``: Hardware Legacy Flip vs Independent
   Flip vs Composed Flip).

2. ``DxgiVirtualPhotodiode`` + ``run_software_benchmark``: Pure-Python ``ctypes``
   DXGI Desktop Duplication (``IDXGIOutputDuplication``) + Win32 ``SendInput``
   virtual controller harness. Reuses our exact ``lag_test_payload.s``
   (pure ``#000000`` on ``A``, pure ``#FFFFFF`` on ``X``, auto-boot straight into
   2P 99-stock Versus) with uniform sub-frame phase jitter ``U(0, 16.683 ms)``
   and kernel ``LastPresentTime`` QPC timestamps to measure Input-to-Present
   latency and continuous Present-to-Present frame pacing across Brawl Online,
   EmissaryRecomp, Brawlback, and regular Project+ Dolphin without touching the
   Lossless Adapter hardware or photodiode sensor.

Hardware safety:
  - Never imports or opens USB / Lossless Adapter devices.
  - Forces virtual keyboard pads (``SIDevice0 = 6``, ``SIDevice2..3 = 0``,
    ``SDL_JOYSTICK_HIDAPI_GAMECUBE = 0``), read-only ``sd.raw``, and muted audio
    inside isolated temporary directories.
"""

from __future__ import annotations

import atexit
import csv
import ctypes
import html
import itertools
import json
import math
import os
import random
import shutil
import statistics
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .analysis import OUTLIER_WINDOW_MS, linear_quantile
from .config_audit import (
    FRAME_MS,
    AuditReport,
    audit_dolphin_setup,
    audit_emissary_setup,
    normalize_brawlback_backend,
    parse_ini,
    read_brawlback_client_settings,
    _ini_get,
)
from .payload import DEFAULT_STAGE_PRESET, resolve_stage_preset

# =============================================================================
# EmissaryRecomp keyboard_bindings.dat (Aurora pad.cpp KBND v3)
# =============================================================================

_EMISSARY_KBND_MAGIC = b"KBND"
_EMISSARY_KBND_VERSION = 3
_PAD_KEY_INVALID = -1
# SDL3 USB HID scancodes: X = 27 (GC A, matching Dolphin default), C = 6 (GC X)
SDL_SCANCODE_C = 6
SDL_SCANCODE_X = 27
# Win32 hardware scan codes (US QWERTY Set 1) for SendInput KEYEVENTF_SCANCODE
WIN_SCANCODE_X = 0x2D  # GC Button A (Black)
WIN_SCANCODE_C = 0x2E  # GC Button X (White)

# Exact g_defaultKeys button bitmask order verified in aurora-main/lib/dolphin/pad/pad.cpp
_EMISSARY_DEFAULT_BUTTONS = (
    0x0100,  # PAD_BUTTON_A
    0x0200,  # PAD_BUTTON_B
    0x0400,  # PAD_BUTTON_X
    0x0800,  # PAD_BUTTON_Y
    0x1000,  # PAD_BUTTON_START
    0x0010,  # PAD_TRIGGER_Z
    0x0040,  # PAD_TRIGGER_L
    0x0020,  # PAD_TRIGGER_R
    0x0008,  # PAD_BUTTON_UP
    0x0004,  # PAD_BUTTON_DOWN
    0x0001,  # PAD_BUTTON_LEFT
    0x0002,  # PAD_BUTTON_RIGHT
)
_EMISSARY_AXIS_COUNT = 10


def build_emissary_keyboard_bindings_dat(
    *,
    scancode_a: int = SDL_SCANCODE_X,
    scancode_x: int = SDL_SCANCODE_C,
) -> bytes:
    """Serialize an Aurora ``UserData/keyboard_bindings.dat`` (KBND v3) for Port 1.

    Matches ``load_keyboard_bindings()`` / ``save_keyboard_bindings()`` in
    ``EmissaryRecomp/wiicompiled/aurora-main/lib/dolphin/pad/pad.cpp``:
      - 4-byte magic ``b"KBND"`` (``SBIG('KBND')`` written LE on x86)
      - 4-byte signed int32 LE version ``3``
      - 24 bytes zero padding to 32-byte aligned ``dataStart``
      - 4 ports, each: 1-byte ``mappingsSet``, 12x ``PADKeyButtonBinding``
        (``<iH2x``), 10x ``PADKeyAxisBinding`` (``<iHh``).
    """
    buf = bytearray()
    buf += _EMISSARY_KBND_MAGIC
    buf += struct.pack("<i", _EMISSARY_KBND_VERSION)
    buf += b"\x00" * (32 - len(buf))

    for port in range(4):
        active = 1 if port == 0 else 0
        buf += struct.pack("<B", active)
        for btn_mask in _EMISSARY_DEFAULT_BUTTONS:
            sc = _PAD_KEY_INVALID
            if port == 0:
                if btn_mask == 0x0100:  # PAD_BUTTON_A
                    sc = scancode_a
                elif btn_mask == 0x0400:  # PAD_BUTTON_X
                    sc = scancode_x
            buf += struct.pack("<iH2x", sc, btn_mask)
        for axis_id in range(_EMISSARY_AXIS_COUNT):
            buf += struct.pack("<iHh", _PAD_KEY_INVALID, axis_id, 0)
    return bytes(buf)


# =============================================================================
# PresentMon ETW Recorder & Telemetry Parser (v1.x and v2.x CSV compatible)
# =============================================================================


@dataclass
class PresentTelemetrySummary:
    """Frame pacing, GPU render time, display queue, and Windows flip model telemetry."""

    source: str  # "presentmon" or "dxgi_duplication"
    frames_captured: int
    dropped_frames: int
    duration_s: float
    avg_fps: float
    fps_1pct_low: float
    fps_01pct_low: float
    frame_time_avg_ms: float
    frame_time_std_ms: float
    frame_time_p50_ms: float
    frame_time_p95_ms: float
    frame_time_p99_ms: float
    frame_time_p999_ms: float
    frame_time_max_ms: float
    stutters_over_20ms: int
    stutters_over_25ms: int
    gpu_render_avg_ms: float | None = None
    gpu_render_p99_ms: float | None = None
    present_api_avg_ms: float | None = None
    present_api_p99_ms: float | None = None
    display_latency_avg_ms: float | None = None
    display_latency_p99_ms: float | None = None
    display_latency_label: str = "MsUntilDisplayed"
    primary_present_mode: str = ""
    present_modes: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> PresentTelemetrySummary | None:
        if not isinstance(raw, dict):
            return None
        source = str(raw.get("source") or "").strip()
        if not source:
            return None

        def _f(k: str, default: float = 0.0) -> float:
            v = raw.get(k)
            if isinstance(v, bool) or v is None:
                return default
            try:
                fv = float(v)
                return fv if math.isfinite(fv) else default
            except (TypeError, ValueError):
                return default

        def _opt_f(k: str) -> float | None:
            v = raw.get(k)
            if isinstance(v, bool) or v is None:
                return None
            try:
                fv = float(v)
                return fv if math.isfinite(fv) else None
            except (TypeError, ValueError):
                return None

        def _i(k: str, default: int = 0) -> int:
            v = raw.get(k)
            if isinstance(v, bool) or v is None:
                return default
            try:
                return int(v)
            except (TypeError, ValueError):
                return default

        raw_modes = raw.get("present_modes")
        modes: dict[str, int] = {}
        if isinstance(raw_modes, dict):
            for mk, mv in raw_modes.items():
                if not isinstance(mv, bool):
                    try:
                        modes[str(mk)] = int(mv)
                    except (TypeError, ValueError):
                        pass
        raw_notes = raw.get("notes")
        notes = [str(n) for n in raw_notes] if isinstance(raw_notes, list) else []

        return cls(
            source=source,
            frames_captured=_i("frames_captured"),
            dropped_frames=_i("dropped_frames"),
            duration_s=_f("duration_s"),
            avg_fps=_f("avg_fps"),
            fps_1pct_low=_f("fps_1pct_low"),
            fps_01pct_low=_f("fps_01pct_low"),
            frame_time_avg_ms=_f("frame_time_avg_ms"),
            frame_time_std_ms=_f("frame_time_std_ms"),
            frame_time_p50_ms=_f("frame_time_p50_ms"),
            frame_time_p95_ms=_f("frame_time_p95_ms"),
            frame_time_p99_ms=_f("frame_time_p99_ms"),
            frame_time_p999_ms=_f("frame_time_p999_ms"),
            frame_time_max_ms=_f("frame_time_max_ms"),
            stutters_over_20ms=_i("stutters_over_20ms"),
            stutters_over_25ms=_i("stutters_over_25ms"),
            gpu_render_avg_ms=_opt_f("gpu_render_avg_ms"),
            gpu_render_p99_ms=_opt_f("gpu_render_p99_ms"),
            present_api_avg_ms=_opt_f("present_api_avg_ms"),
            present_api_p99_ms=_opt_f("present_api_p99_ms"),
            display_latency_avg_ms=_opt_f("display_latency_avg_ms"),
            display_latency_p99_ms=_opt_f("display_latency_p99_ms"),
            display_latency_label=str(raw.get("display_latency_label") or "MsUntilDisplayed"),
            primary_present_mode=str(raw.get("primary_present_mode") or ""),
            present_modes=modes,
            notes=notes,
        )


def compute_frame_pacing_summary(
    frame_times_ms: Sequence[float],
    *,
    source: str = "dxgi_duplication",
    dropped_frames: int = 0,
    gpu_render_ms: Sequence[float] = (),
    present_api_ms: Sequence[float] = (),
    display_latency_ms: Sequence[float] = (),
    display_latency_label: str = "MsUntilDisplayed",
    present_modes: dict[str, int] | None = None,
    notes: Sequence[str] = (),
) -> PresentTelemetrySummary:
    """Compute frame-pacing percentiles, 1%/0.1% lows, and stutter counts."""
    valid = sorted(float(x) for x in frame_times_ms if math.isfinite(x) and x > 0.0)
    n = len(valid)
    if n == 0:
        return PresentTelemetrySummary(
            source=source,
            frames_captured=0,
            dropped_frames=dropped_frames,
            duration_s=0.0,
            avg_fps=0.0,
            fps_1pct_low=0.0,
            fps_01pct_low=0.0,
            frame_time_avg_ms=0.0,
            frame_time_std_ms=0.0,
            frame_time_p50_ms=0.0,
            frame_time_p95_ms=0.0,
            frame_time_p99_ms=0.0,
            frame_time_p999_ms=0.0,
            frame_time_max_ms=0.0,
            stutters_over_20ms=0,
            stutters_over_25ms=0,
            present_modes=dict(present_modes or {}),
            notes=list(notes),
        )

    total_ms = sum(valid)
    avg_ms = total_ms / n
    std_ms = statistics.pstdev(valid) if n > 1 else 0.0
    p50 = linear_quantile(valid, 0.50)
    p95 = linear_quantile(valid, 0.95)
    p99 = linear_quantile(valid, 0.99)
    p999 = linear_quantile(valid, 0.999)
    max_ms = valid[-1]
    avg_fps = 1000.0 / avg_ms if avg_ms > 0 else 0.0
    fps_1pct = 1000.0 / p99 if p99 > 0 else 0.0
    fps_01pct = 1000.0 / p999 if p999 > 0 else 0.0

    def _stats_opt(vals: Sequence[float]) -> tuple[float | None, float | None]:
        clean = sorted(float(v) for v in vals if math.isfinite(v) and v >= 0.0)
        if not clean:
            return None, None
        return sum(clean) / len(clean), linear_quantile(clean, 0.99)

    gpu_avg, gpu_p99 = _stats_opt(gpu_render_ms)
    api_avg, api_p99 = _stats_opt(present_api_ms)
    disp_avg, disp_p99 = _stats_opt(display_latency_ms)

    modes = dict(present_modes or {})
    primary_mode = max(modes.items(), key=lambda kv: kv[1])[0] if modes else ""

    return PresentTelemetrySummary(
        source=source,
        frames_captured=n,
        dropped_frames=dropped_frames,
        duration_s=total_ms / 1000.0,
        avg_fps=avg_fps,
        fps_1pct_low=fps_1pct,
        fps_01pct_low=fps_01pct,
        frame_time_avg_ms=avg_ms,
        frame_time_std_ms=std_ms,
        frame_time_p50_ms=p50,
        frame_time_p95_ms=p95,
        frame_time_p99_ms=p99,
        frame_time_p999_ms=p999,
        frame_time_max_ms=max_ms,
        stutters_over_20ms=sum(1 for x in valid if x > 20.0),
        stutters_over_25ms=sum(1 for x in valid if x > 25.0),
        gpu_render_avg_ms=gpu_avg,
        gpu_render_p99_ms=gpu_p99,
        present_api_avg_ms=api_avg,
        present_api_p99_ms=api_p99,
        display_latency_avg_ms=disp_avg,
        display_latency_p99_ms=disp_p99,
        display_latency_label=display_latency_label,
        primary_present_mode=primary_mode,
        present_modes=modes,
        notes=list(notes),
    )


def find_presentmon_exe(explicit_path: Path | str | None = None) -> Path | None:
    """Locate Intel PresentMon CLI executable if installed on Windows."""
    if explicit_path:
        p = Path(explicit_path)
        return p if p.is_file() else None
    if os.name != "nt":
        return None
    # Prefer CLI executable (PresentMonConsole.exe) over Intel v2 desktop GUI (PresentMon.exe)
    for name in ("PresentMonConsole.exe", "PresentMon.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    search_dirs: list[Path] = []
    for env_key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        root = os.environ.get(env_key)
        if not root:
            continue
        rp = Path(root)
        search_dirs.extend(
            [
                rp / "Intel" / "PresentMon" / "PresentMonApplication",
                rp / "Intel" / "PresentMon",
                rp / "PresentMon",
                rp / "Programs" / "PresentMon",
            ]
        )
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in ("PresentMonConsole.exe", "PresentMon-*-x64.exe", "PresentMon.exe"):
            for cand in sorted(d.glob(pat), reverse=True):
                if cand.is_file():
                    return cand
    return None


def _parse_float_cell(row: dict[str, str], *keys: str) -> float | None:
    for k in keys:
        raw = row.get(k)
        if raw is None:
            continue
        s = raw.strip()
        if not s or s.upper() in ("NA", "N/A", "NAN", "INF", "-INF"):
            continue
        try:
            v = float(s)
            if math.isfinite(v):
                return v
        except ValueError:
            continue
    return None


def parse_presentmon_csv(
    csv_path: Path,
    *,
    skip_initial_seconds: float = 2.0,
) -> PresentTelemetrySummary | None:
    """Parse an Intel PresentMon v1.x or v2.x CSV capture into a telemetry summary."""
    if not csv_path.is_file():
        return None
    try:
        text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    reader = csv.DictReader(lines)
    if not reader.fieldnames:
        return None

    # Normalize column name lookup case-insensitively
    frame_times: list[float] = []
    gpu_render: list[float] = []
    present_api: list[float] = []
    disp_lat: list[float] = []
    saw_ms_until_displayed = False
    saw_v2_display_latency = False
    modes: dict[str, int] = {}
    dropped = 0
    t_first: float | None = None

    for raw_row in reader:
        row = {k.strip().lower(): (v or "") for k, v in raw_row.items() if k is not None}
        ts = _parse_float_cell(row, "timeinseconds", "cpu_start_time", "cpustarttime")
        if ts is None:
            ts_ms = _parse_float_cell(row, "timeinms", "cpustarttimeinms")
            if ts_ms is not None:
                ts = ts_ms / 1000.0
        if ts is not None:
            if t_first is None:
                t_first = ts
            if skip_initial_seconds > 0.0 and (ts - t_first) < skip_initial_seconds:
                continue

        ft = _parse_float_cell(row, "msbetweenpresents", "frametime", "msbetweenappstart")
        if ft is None or ft <= 0.0:
            continue
        frame_times.append(ft)

        drop_raw = (row.get("dropped") or "").strip().lower()
        if drop_raw in ("1", "true", "yes"):
            dropped += 1

        # GPU render duration only (do NOT conflate PresentMon v2 MsGPULatency/GPULatency, which is CPU->GPU queue)
        gpu = _parse_float_cell(
            row,
            "msuntilrendercomplete",
            "msgputime",
            "msgpubusy",
            "gputime",
            "gpubusy",
            "gpuduration",
        )
        if gpu is not None and gpu >= 0.0:
            gpu_render.append(gpu)

        api = _parse_float_cell(row, "msinpresentapi")
        if api is not None and api >= 0.0:
            present_api.append(api)

        disp_v1 = _parse_float_cell(row, "msuntildisplayed")
        if disp_v1 is not None and disp_v1 >= 0.0:
            disp_lat.append(disp_v1)
            saw_ms_until_displayed = True
        else:
            disp_v2 = _parse_float_cell(row, "displaylatency")
            if disp_v2 is not None and disp_v2 >= 0.0:
                disp_lat.append(disp_v2)
                saw_v2_display_latency = True

        pm = (row.get("presentmode") or "").strip()
        if pm:
            modes[pm] = modes.get(pm, 0) + 1

    if not frame_times:
        return None

    disp_label = (
        "DisplayLatency"
        if (saw_v2_display_latency and not saw_ms_until_displayed)
        else "MsUntilDisplayed"
    )
    notes: list[str] = []
    if skip_initial_seconds > 0.0:
        notes.append(f"Excluded initial {skip_initial_seconds:.1f}s boot/load warm-up from PresentMon stats.")
    return compute_frame_pacing_summary(
        frame_times,
        source="presentmon",
        dropped_frames=dropped,
        gpu_render_ms=gpu_render,
        present_api_ms=present_api,
        display_latency_ms=disp_lat,
        display_latency_label=disp_label,
        present_modes=modes,
        notes=notes,
    )


_PRESENTMON_SESSION_SEQ = itertools.count(1)
_ACTIVE_PRESENTMON_LOCK = threading.Lock()
_ACTIVE_PRESENTMON_RECORDERS: weakref.WeakSet[PresentMonRecorder] = weakref.WeakSet()
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return Windows subprocess kwargs that suppress console windows."""
    if os.name != "nt":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return kwargs


def _read_text_auto(path: Path) -> str:
    """Read a text log that may be UTF-16 (Windows console tools) or UTF-8."""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or (b"\x00" in raw[:256]):
        try:
            return raw.decode("utf-16", errors="replace").replace("\x00", "").strip()
        except UnicodeError:
            pass
    return raw.decode("utf-8-sig", errors="replace").strip()


def _attach_kill_on_close_job(proc: subprocess.Popen[Any]) -> int | None:
    """Attach a Windows child process to a KILL_ON_JOB_CLOSE Job Object (best-effort)."""
    if os.name != "nt":
        return None
    proc_handle = getattr(proc, "_handle", None)
    if not isinstance(proc_handle, int) or proc_handle <= 0:
        return None
    try:
        from ctypes import wintypes

        class _JobBasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JobExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JobBasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JobExtendedLimit()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        ok_assign = bool(ok_set) and bool(
            kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(proc_handle))
        )
        if not ok_assign:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:
        return None


def _close_job_handle(job_handle: int | None) -> None:
    """Close a Win32 Job Object handle safely."""
    if os.name != "nt" or not job_handle:
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(wintypes.HANDLE(job_handle))
    except Exception:
        pass


def _cleanup_active_presentmon_recorders() -> None:
    """Gracefully stop any active PresentMon sidecars on interpreter exit."""
    with _ACTIVE_PRESENTMON_LOCK:
        active = list(_ACTIVE_PRESENTMON_RECORDERS)
    for rec in active:
        try:
            rec.stop_and_parse()
        except Exception:
            pass


atexit.register(_cleanup_active_presentmon_recorders)


class PresentMonRecorder:
    """Best-effort read-only PresentMon ETW sidecar attached to an emulator PID.

    Runs silently with ``CREATE_NO_WINDOW`` / ``SW_HIDE`` on Windows, uses a
    private ``--session_name`` so existing user ETW telemetry tools are never
    disrupted, binds the sidecar to a ``KILL_ON_JOB_CLOSE`` Windows Job Object
    as a crash safety net, drains stderr to a temporary log file instead of a
    pipe, and shuts down cleanly via ``--terminate_existing_session`` as soon
    as the target emulator exits.
    """

    def __init__(
        self,
        *,
        presentmon_exe: Path | str | None = None,
        skip_initial_seconds: float = 4.0,
    ) -> None:
        self.exe = find_presentmon_exe(presentmon_exe)
        self.skip_initial_seconds = max(0.0, float(skip_initial_seconds))
        self._lock = threading.Lock()
        self._tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
        self._csv_path: Path | None = None
        self._stderr_path: Path | None = None
        self._stderr_fh: Any | None = None
        self._session_name: str = ""
        self._proc: subprocess.Popen[bytes] | None = None
        self._job_handle: int | None = None
        self.status_message: str = ""

    @property
    def available(self) -> bool:
        return self.exe is not None

    def _cleanup_resources(self) -> None:
        with _ACTIVE_PRESENTMON_LOCK:
            _ACTIVE_PRESENTMON_RECORDERS.discard(self)
        if self._stderr_fh is not None:
            try:
                self._stderr_fh.close()
            except OSError:
                pass
            self._stderr_fh = None
        if self._job_handle is not None:
            _close_job_handle(self._job_handle)
            self._job_handle = None
        if self._tmp_ctx is not None:
            try:
                self._tmp_ctx.cleanup()
            except OSError:
                pass
            self._tmp_ctx = None
        self._csv_path = None
        self._stderr_path = None
        self._session_name = ""

    def start(self, target_pid: int) -> bool:
        if self.exe is None:
            self.status_message = (
                "PresentMon CLI not found (optional); install Intel PresentMon or pass --presentmon "
                "for kernel PresentMode and GPU/display-queue telemetry."
            )
            return False
        with self._lock:
            if self._proc is not None:
                self._stop_proc_locked()
            self._cleanup_resources()
            self._tmp_ctx = tempfile.TemporaryDirectory(prefix="pplus-presentmon-", ignore_cleanup_errors=True)
            tmp_dir = Path(self._tmp_ctx.name)
            self._csv_path = tmp_dir / "presentmon.csv"
            self._stderr_path = tmp_dir / "presentmon.stderr.log"
            self._session_name = (
                f"pplus-lag-test-{os.getpid()}-{int(target_pid)}-{next(_PRESENTMON_SESSION_SEQ)}"
            )
            cmd = [
                str(self.exe),
                "--session_name",
                self._session_name,
                "--process_id",
                str(int(target_pid)),
                "--output_file",
                str(self._csv_path),
                "--terminate_on_proc_exit",
                "--no_console_stats",
            ]
            try:
                self._stderr_fh = open(self._stderr_path, "wb")
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=self._stderr_fh,
                    **_hidden_subprocess_kwargs(),
                )
                self._job_handle = _attach_kill_on_close_job(self._proc)
                with _ACTIVE_PRESENTMON_LOCK:
                    _ACTIVE_PRESENTMON_RECORDERS.add(self)
                # Brief check to catch immediate permission/argument errors (ETW requires Admin or Performance Log Users)
                time.sleep(0.25)
                rc = self._proc.poll()
                if rc is not None:
                    if self._stderr_fh is not None:
                        try:
                            self._stderr_fh.flush()
                            self._stderr_fh.close()
                        except OSError:
                            pass
                        self._stderr_fh = None
                    err_txt = ""
                    if self._stderr_path is not None and self._stderr_path.is_file():
                        err_txt = _read_text_auto(self._stderr_path)
                    self.status_message = (
                        f"PresentMon exited immediately (rc={rc}): "
                        f"{err_txt or 'ETW access denied (run elevated or join Performance Log Users)'}."
                    )
                    self._proc = None
                    self._cleanup_resources()
                    return False
                self.status_message = f"PresentMon ETW recording attached to PID {target_pid} ({self.exe.name})."
                return True
            except OSError as exc:
                self.status_message = f"Could not start PresentMon: {exc}"
                self._stop_proc_locked()
                self._cleanup_resources()
                return False
            except BaseException:
                self._stop_proc_locked()
                self._cleanup_resources()
                raise

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            # 1. Brief grace window for --terminate_on_proc_exit (elevated runs self-exit quickly;
            #    non-elevated Performance Log Users runs do not trigger --terminate_on_proc_exit).
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    # 2. Request graceful, hidden teardown of our private ETW session only
                    if self.exe is not None and self._session_name:
                        try:
                            subprocess.run(
                                [
                                    str(self.exe),
                                    "--session_name",
                                    self._session_name,
                                    "--terminate_existing_session",
                                ],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=3.0,
                                check=False,
                                **_hidden_subprocess_kwargs(),
                            )
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    try:
                        proc.wait(timeout=2.5)
                    except subprocess.TimeoutExpired:
                        # 3. Last resort fallback if PresentMon hung
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=2.0)
                            except subprocess.TimeoutExpired:
                                pass
            else:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            self._proc = None

    def stop_and_parse(self) -> PresentTelemetrySummary | None:
        with self._lock:
            if self._proc is None and self._csv_path is None:
                return None
            try:
                self._stop_proc_locked()
                if self._csv_path is None:
                    return None
                summary = parse_presentmon_csv(
                    self._csv_path,
                    skip_initial_seconds=self.skip_initial_seconds,
                )
                if summary is None and not self.status_message.startswith("PresentMon exited"):
                    self.status_message = "PresentMon captured 0 frames (check ETW permissions or display output)."
                return summary
            finally:
                self._cleanup_resources()


def present_telemetry_diagnostics(telemetry: PresentTelemetrySummary) -> list[dict[str, str]]:
    """Generate actionable diagnostics from PresentMon / DXGI frame-pacing telemetry."""
    diags: list[dict[str, str]] = []
    pm = telemetry.primary_present_mode
    pm_low = pm.lower()
    if pm:
        if "composed" in pm_low:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Windows DWM composition active ({pm})",
                    "detail": (
                        "Swapchain fell back to DWM composition instead of Hardware Flip / Independent Flip, "
                        "which commonly adds 1 to 2 frames of display queue latency."
                    ),
                }
            )
        elif "hardware" in pm_low and "flip" in pm_low:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Direct hardware flip active ({pm})",
                    "detail": "Bypassed Windows DWM compositor overhead during presentation.",
                }
            )

    if telemetry.frames_captured >= 60:
        if telemetry.stutters_over_25ms > 0:
            diags.append(
                {
                    "severity": "warn",
                    "title": f"Frame-pacing hitches detected ({telemetry.stutters_over_25ms} frames > 25 ms, max {telemetry.frame_time_max_ms:.1f} ms)",
                    "detail": (
                        f"Avg {telemetry.avg_fps:.1f} FPS | 1% low {telemetry.fps_1pct_low:.1f} FPS | "
                        f"p99 frame time {telemetry.frame_time_p99_ms:.2f} ms."
                    ),
                }
            )
        elif telemetry.frame_time_p99_ms <= 18.5:
            diags.append(
                {
                    "severity": "pass",
                    "title": f"Tight frame pacing (p99 {telemetry.frame_time_p99_ms:.2f} ms, 0 hitches > 25 ms)",
                    "detail": f"Avg {telemetry.avg_fps:.1f} FPS | 1% low {telemetry.fps_1pct_low:.1f} FPS (n={telemetry.frames_captured} frames).",
                }
            )

    # Present-to-Display queue threshold applies only to MsUntilDisplayed (not v2 total DisplayLatency)
    if (
        telemetry.display_latency_avg_ms is not None
        and telemetry.display_latency_label == "MsUntilDisplayed"
        and telemetry.display_latency_avg_ms > 22.0
    ):
        diags.append(
            {
                "severity": "warn",
                "title": f"High Present-to-Display queue ({telemetry.display_latency_avg_ms:.2f} ms avg)",
                "detail": "Frames are waiting > 1.3 frames between Present() and scanout flip; check VSync, fullscreen mode, and GPU flip queue.",
            }
        )
    return diags


# =============================================================================
# Pure-Python Win32 DXGI Desktop Duplication + SendInput Virtual Photodiode
# =============================================================================

_DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
_DXGI_ERROR_NOT_FOUND = 0x887A0002
_DXGI_ERROR_UNSUPPORTED = 0x887A0004
_DXGI_ERROR_ACCESS_LOST = 0x887A0026
_DXGI_ERROR_SESSION_DISCONNECTED = 0x887A0028
_E_ACCESSDENIED = 0x80070005


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", ctypes.c_wchar * 32),
        ("DesktopCoordinates", _RECT),
        ("AttachedToDesktop", ctypes.c_int),
        ("Rotation", ctypes.c_uint),
        ("Monitor", ctypes.c_void_p),
    ]


class _DXGI_OUTDUPL_POINTER_POSITION(ctypes.Structure):
    _fields_ = [("Position", _POINT), ("Visible", ctypes.c_int)]


class _DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_int64),
        ("LastMouseUpdateTime", ctypes.c_int64),
        ("AccumulatedFrames", ctypes.c_uint),
        ("RectsCoalesced", ctypes.c_int),
        ("ProtectedContentMaskedOut", ctypes.c_int),
        ("PointerPosition", _DXGI_OUTDUPL_POINTER_POSITION),
        ("TotalMetadataBufferSize", ctypes.c_uint),
        ("PointerShapeBufferSize", ctypes.c_uint),
    ]


class _DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [("Count", ctypes.c_uint), ("Quality", ctypes.c_uint)]


class _D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint),
        ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint),
        ("SampleDesc", _DXGI_SAMPLE_DESC),
        ("Usage", ctypes.c_uint),
        ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint),
        ("MiscFlags", ctypes.c_uint),
    ]


class _D3D11_BOX(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_uint),
        ("top", ctypes.c_uint),
        ("front", ctypes.c_uint),
        ("right", ctypes.c_uint),
        ("bottom", ctypes.c_uint),
        ("back", ctypes.c_uint),
    ]


class _D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint),
        ("DepthPitch", ctypes.c_uint),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


class _PMC(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_WIN32_APIS: dict[str, Any] | None = None
_DPI_AWARENESS_SET = False
_COM_PROTO_CACHE: dict[tuple[Any, tuple[Any, ...]], Any] = {}


def _win32() -> dict[str, Any]:
    """Return dedicated WinDLL instances with explicit 64-bit safe argtypes/restype."""
    global _WIN32_APIS
    if _WIN32_APIS is not None:
        return _WIN32_APIS

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    k32.QueryPerformanceFrequency.restype = ctypes.c_int
    k32.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    k32.QueryPerformanceCounter.restype = ctypes.c_int
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    k32.GetProcessTimes.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.GetCurrentThreadId.argtypes = []
    k32.GetCurrentThreadId.restype = ctypes.c_uint32

    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), ctypes.c_uint32]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.SendInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(_INPUT), ctypes.c_int]
    u32.SendInput.restype = ctypes.c_uint32
    u32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u32.IsWindowVisible.restype = ctypes.c_int
    u32.IsIconic.argtypes = [ctypes.c_void_p]
    u32.IsIconic.restype = ctypes.c_int
    u32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    u32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    u32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    u32.GetClientRect.restype = ctypes.c_int
    u32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(_POINT)]
    u32.ClientToScreen.restype = ctypes.c_int
    u32.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_ssize_t]
    u32.EnumWindows.restype = ctypes.c_int
    u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u32.ShowWindow.restype = ctypes.c_int
    u32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    u32.SetForegroundWindow.restype = ctypes.c_int
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = ctypes.c_void_p
    u32.BringWindowToTop.argtypes = [ctypes.c_void_p]
    u32.BringWindowToTop.restype = ctypes.c_int
    u32.AttachThreadInput.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
    u32.AttachThreadInput.restype = ctypes.c_int
    u32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    u32.MonitorFromWindow.restype = ctypes.c_void_p
    u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u32.SetCursorPos.restype = ctypes.c_int

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.timeBeginPeriod.argtypes = [ctypes.c_uint32]
    winmm.timeBeginPeriod.restype = ctypes.c_uint32
    winmm.timeEndPeriod.argtypes = [ctypes.c_uint32]
    winmm.timeEndPeriod.restype = ctypes.c_uint32

    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_uint32

    d3d11 = ctypes.WinDLL("d3d11")
    d3d11.D3D11CreateDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    d3d11.D3D11CreateDevice.restype = ctypes.c_uint32

    _WIN32_APIS = {
        "k32": k32,
        "psapi": psapi,
        "u32": u32,
        "winmm": winmm,
        "dxgi": dxgi,
        "d3d11": d3d11,
    }
    return _WIN32_APIS


def _enable_dpi_awareness() -> None:
    """Opt into per-monitor DPI awareness before querying window rects on scaled displays."""
    global _DPI_AWARENESS_SET
    if os.name != "nt" or _DPI_AWARENESS_SET:
        return
    _DPI_AWARENESS_SET = True
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_int32
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        pass


def _qpc_freq() -> int:
    if os.name != "nt":
        return 1_000_000_000
    f = ctypes.c_int64()
    _win32()["k32"].QueryPerformanceFrequency(ctypes.byref(f))
    return int(f.value)


def _qpc_now() -> int:
    if os.name != "nt":
        return time.perf_counter_ns()
    c = ctypes.c_int64()
    _win32()["k32"].QueryPerformanceCounter(ctypes.byref(c))
    return int(c.value)


def _qpc_sleep_ms(ms: float, freq: int) -> None:
    """High-precision hybrid sleep + QPC spin for sub-0.1 ms phase jitter release."""
    if ms <= 0.0:
        return
    target = _qpc_now() + int((ms / 1000.0) * freq)
    # Sleep bulk duration leaving ~1.5 ms for crisp QPC spin
    if ms > 2.5:
        time.sleep((ms - 1.5) / 1000.0)
    while _qpc_now() < target:
        pass


def _send_scancode(scancode: int, *, key_up: bool = False) -> bool:
    """Inject a hardware scan code via Win32 SendInput (works with DInput & SDL3)."""
    if os.name != "nt":
        return True
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_SCANCODE = 0x0008
    flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if key_up else 0)
    inp = _INPUT(
        type=1,  # INPUT_KEYBOARD
        u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=scancode, dwFlags=flags, time=0, dwExtraInfo=0)),
    )
    sent = int(_win32()["u32"].SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))
    return sent == 1


def _find_process_render_window(pid: int) -> tuple[int, tuple[int, int, int, int]] | None:
    """Find the largest visible window belonging to ``pid`` and its screen client rect."""
    if os.name != "nt":
        return None
    _enable_dpi_awareness()
    u32 = _win32()["u32"]
    found: list[tuple[int, int, tuple[int, int, int, int]]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
    def _cb(hwnd: int, _lparam: int) -> int:
        if not hwnd or not u32.IsWindowVisible(hwnd):
            return 1
        wpid = ctypes.c_uint32()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if int(wpid.value) != pid:
            return 1
        rc = _RECT()
        if not u32.GetClientRect(hwnd, ctypes.byref(rc)):
            return 1
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if w < 160 or h < 120:
            return 1
        tl = _POINT(rc.left, rc.top)
        br = _POINT(rc.right, rc.bottom)
        u32.ClientToScreen(hwnd, ctypes.byref(tl))
        u32.ClientToScreen(hwnd, ctypes.byref(br))
        found.append((w * h, int(hwnd), (tl.x, tl.y, br.x, br.y)))
        return 1

    u32.EnumWindows(_cb, 0)
    if not found:
        return None
    found.sort(key=lambda item: item[0], reverse=True)
    _, hwnd, rect = found[0]
    return hwnd, rect


def _focus_window(hwnd: int) -> bool:
    """Bring ``hwnd`` to foreground without un-maximizing borderless windows."""
    if os.name != "nt" or not hwnd:
        return False
    apis = _win32()
    u32 = apis["u32"]
    k32 = apis["k32"]
    try:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE only if minimized
        fg = u32.GetForegroundWindow()
        if fg and int(fg) == int(hwnd):
            return True
        cur_tid = int(k32.GetCurrentThreadId())
        fg_tid = int(u32.GetWindowThreadProcessId(fg, None)) if fg else 0
        tgt_tid = int(u32.GetWindowThreadProcessId(hwnd, None))
        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, 1))
            if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                attached_tgt = bool(u32.AttachThreadInput(cur_tid, tgt_tid, 1))
            u32.BringWindowToTop(hwnd)
            u32.SetForegroundWindow(hwnd)
        finally:
            if attached_tgt:
                u32.AttachThreadInput(cur_tid, tgt_tid, 0)
            if attached_fg:
                u32.AttachThreadInput(cur_tid, fg_tid, 0)
        return int(u32.GetForegroundWindow() or 0) == int(hwnd)
    except Exception:
        return False


def _move_cursor_away(rect: tuple[int, int, int, int]) -> None:
    """Move cursor to a corner of the target window so it never covers the center sample pixel."""
    if os.name != "nt":
        return
    try:
        _win32()["u32"].SetCursorPos(int(rect[0]) + 4, int(rect[1]) + 4)
    except Exception:
        pass


def _read_process_resource_usage(pid: int) -> tuple[float, float]:
    """Return ``(total_cpu_seconds, peak_working_set_mib)`` for a Windows process."""
    if os.name != "nt":
        return 0.0, 0.0
    apis = _win32()
    k32 = apis["k32"]
    psapi = apis["psapi"]
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return 0.0, 0.0
    try:
        ct = ctypes.c_uint64()
        et = ctypes.c_uint64()
        kt = ctypes.c_uint64()
        ut = ctypes.c_uint64()
        cpu_s = 0.0
        if k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            cpu_s = (kt.value + ut.value) / 1e7

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        peak_mib = 0.0
        try:
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                peak_mib = pmc.PeakWorkingSetSize / (1024.0 * 1024.0)
        except (AttributeError, OSError):
            pass
        return cpu_s, peak_mib
    finally:
        k32.CloseHandle(handle)


def _com_call(ptr: ctypes.c_void_p, vtable_idx: int, restype: Any, argtypes: Sequence[Any], *args: Any) -> Any:
    key = (restype, tuple(argtypes))
    proto = _COM_PROTO_CACHE.get(key)
    if proto is None:
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        _COM_PROTO_CACHE[key] = proto
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return proto(vtable[vtable_idx])(ptr, *args)


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    if ptr is not None and ptr.value:
        try:
            _com_call(ptr, 2, ctypes.c_uint32, [])
        except Exception:
            pass
        ptr.value = None


def _decode_staging_pixel(ptr_addr: int, dxgi_format: int) -> tuple[int, int, int]:
    """Decode a 1x1 mapped desktop pixel to 8-bit ``(r, g, b)`` across SDR/10-bit/HDR formats."""
    if dxgi_format in (28, 29):  # DXGI_FORMAT_R8G8B8A8_UNORM / _SRGB
        rgba = (ctypes.c_ubyte * 4).from_address(ptr_addr)
        return int(rgba[0]), int(rgba[1]), int(rgba[2])
    if dxgi_format == 24:  # DXGI_FORMAT_R10G10B10A2_UNORM
        word = ctypes.c_uint32.from_address(ptr_addr).value
        r = (word & 0x3FF) >> 2
        g = ((word >> 10) & 0x3FF) >> 2
        b = ((word >> 20) & 0x3FF) >> 2
        return int(r), int(g), int(b)
    if dxgi_format == 10:  # DXGI_FORMAT_R16G16B16A16_FLOAT (scRGB HDR)
        raw = bytes((ctypes.c_ubyte * 8).from_address(ptr_addr))
        rf, gf, bf, _ = struct.unpack("<eeee", raw)

        def _to8(v: float) -> int:
            if not math.isfinite(v) or v <= 0.0:
                return 0
            return min(255, int(round(min(1.0, v) * 255.0)))

        return _to8(rf), _to8(gf), _to8(bf)
    # Default: DXGI_FORMAT_B8G8R8A8_UNORM (87) / _SRGB (91)
    bgra = (ctypes.c_ubyte * 4).from_address(ptr_addr)
    return int(bgra[2]), int(bgra[1]), int(bgra[0])


class DxgiVirtualPhotodiode:
    """Zero-dependency Windows DXGI Desktop Duplication center-pixel observer.

    Enumerates all DXGI adapters and outputs to create its D3D11 device on the
    exact GPU adapter driving the target display (essential on hybrid iGPU + dGPU
    laptops), reads a ``1x1`` staging pixel in < 0.1 ms, and returns Windows'
    kernel ``LastPresentTime`` QPC timestamp and ``AccumulatedFrames`` count.
    """

    def __init__(self, target_hwnd: int = 0) -> None:
        if os.name != "nt":
            raise RuntimeError("DXGI Desktop Duplication requires Windows.")
        self._target_hwnd = target_hwnd
        self._adapter = ctypes.c_void_p()
        self._output = ctypes.c_void_p()
        self._out1 = ctypes.c_void_p()
        self._dev = ctypes.c_void_p()
        self._ctx = ctypes.c_void_p()
        self._dupl = ctypes.c_void_p()
        self._staging = ctypes.c_void_p()
        self._staging_format: int = 87  # DXGI_FORMAT_B8G8R8A8_UNORM
        self._desktop_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._output_name: str = ""
        self._iid_factory1 = _GUID.from_str("{770aae78-f26f-4dba-a829-253c83d1b387}")
        self._iid_output1 = _GUID.from_str("{00cddea8-939b-4b83-a340-a685226666cc}")
        self._iid_tex2d = _GUID.from_str("{6f15aaf2-d208-4e89-9ab4-489535d34f9c}")
        self._open()

    @property
    def desktop_rect(self) -> tuple[int, int, int, int]:
        return self._desktop_rect

    @property
    def output_name(self) -> str:
        return self._output_name

    def _ensure_staging_texture(self, fmt: int) -> None:
        if self._staging.value and self._staging_format == fmt:
            return
        _com_release(self._staging)
        tdesc = _D3D11_TEXTURE2D_DESC(
            Width=1,
            Height=1,
            MipLevels=1,
            ArraySize=1,
            Format=int(fmt),
            SampleDesc=_DXGI_SAMPLE_DESC(Count=1, Quality=0),
            Usage=3,  # D3D11_USAGE_STAGING
            BindFlags=0,
            CPUAccessFlags=0x20000,  # D3D11_CPU_ACCESS_READ
            MiscFlags=0,
        )
        hr = _com_call(
            self._dev,
            5,
            ctypes.c_uint32,
            [ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(tdesc),
            None,
            ctypes.byref(self._staging),
        )
        if hr != 0:
            raise RuntimeError(f"CreateTexture2D staging failed (format={fmt}, HRESULT {hr:#010x}).")
        self._staging_format = int(fmt)

    def _open(self) -> None:
        _enable_dpi_awareness()
        apis = _win32()
        target_hmon = 0
        if self._target_hwnd:
            target_hmon = int(apis["u32"].MonitorFromWindow(self._target_hwnd, 2) or 0)

        factory = ctypes.c_void_p()
        hr = apis["dxgi"].CreateDXGIFactory1(ctypes.byref(self._iid_factory1), ctypes.byref(factory))
        if hr != 0:
            raise RuntimeError(f"CreateDXGIFactory1 failed (HRESULT {hr:#010x}).")

        chosen: tuple[ctypes.c_void_p, ctypes.c_void_p, tuple[int, int, int, int], str] | None = None
        fallback: tuple[ctypes.c_void_p, ctypes.c_void_p, tuple[int, int, int, int], str] | None = None
        cur_adapter: ctypes.c_void_p | None = None
        cur_output: ctypes.c_void_p | None = None
        kept_adapter = False
        try:
            a_idx = 0
            while True:
                adapter = ctypes.c_void_p()
                hr_a = _com_call(
                    factory,
                    12,
                    ctypes.c_uint32,
                    [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                    a_idx,
                    ctypes.byref(adapter),
                )
                if hr_a == _DXGI_ERROR_NOT_FOUND or hr_a != 0:
                    break
                cur_adapter = adapter
                kept_adapter = False
                o_idx = 0
                while True:
                    output = ctypes.c_void_p()
                    hr_o = _com_call(
                        adapter,
                        7,
                        ctypes.c_uint32,
                        [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                        o_idx,
                        ctypes.byref(output),
                    )
                    if hr_o == _DXGI_ERROR_NOT_FOUND or hr_o != 0:
                        break
                    cur_output = output
                    odesc = _DXGI_OUTPUT_DESC()
                    hr_desc = _com_call(
                        output, 7, ctypes.c_uint32, [ctypes.POINTER(_DXGI_OUTPUT_DESC)], ctypes.byref(odesc)
                    )
                    if hr_desc == 0 and odesc.AttachedToDesktop:
                        rc = odesc.DesktopCoordinates
                        rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                        mon_val = int(odesc.Monitor or 0)
                        if target_hmon and mon_val == target_hmon and chosen is None:
                            chosen = (adapter, output, rect, str(odesc.DeviceName))
                            kept_adapter = True
                            cur_output = None
                        elif fallback is None:
                            fallback = (adapter, output, rect, str(odesc.DeviceName))
                            kept_adapter = True
                            cur_output = None
                        else:
                            _com_release(output)
                            cur_output = None
                    else:
                        _com_release(output)
                        cur_output = None
                    o_idx += 1
                if not kept_adapter:
                    _com_release(adapter)
                cur_adapter = None
                a_idx += 1
        except Exception:
            _com_release(cur_output)
            if cur_adapter is not None and not kept_adapter:
                _com_release(cur_adapter)
            if chosen is not None:
                _com_release(chosen[1])
                _com_release(chosen[0])
            if fallback is not None:
                if chosen is None or fallback[1].value != chosen[1].value:
                    _com_release(fallback[1])
                if chosen is None or fallback[0].value != chosen[0].value:
                    _com_release(fallback[0])
            raise
        finally:
            _com_release(factory)

        pick = chosen or fallback
        if chosen is not None and fallback is not None:
            if fallback[1].value != chosen[1].value:
                _com_release(fallback[1])
            if fallback[0].value != chosen[0].value:
                _com_release(fallback[0])
        if pick is None:
            raise RuntimeError("No attached Windows display output found for DXGI Desktop Duplication.")

        self._adapter, self._output, self._desktop_rect, self._output_name = pick
        try:
            fl = ctypes.c_uint()
            hr = apis["d3d11"].D3D11CreateDevice(
                self._adapter,
                0,  # D3D_DRIVER_TYPE_UNKNOWN (required with explicit adapter)
                None,
                0,
                None,
                0,
                7,  # D3D11_SDK_VERSION
                ctypes.byref(self._dev),
                ctypes.byref(fl),
                ctypes.byref(self._ctx),
            )
            if hr != 0:
                raise RuntimeError(f"D3D11CreateDevice failed (HRESULT {hr:#010x}).")

            hr = _com_call(
                self._output,
                0,
                ctypes.c_uint32,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(self._iid_output1),
                ctypes.byref(self._out1),
            )
            if hr != 0:
                raise RuntimeError(f"QueryInterface(IDXGIOutput1) failed (HRESULT {hr:#010x}).")

            self._create_duplication(retries=3)
            self._ensure_staging_texture(87)
        except Exception:
            self.close()
            raise

    def _create_duplication(self, *, retries: int = 5) -> None:
        _com_release(self._dupl)
        last_hr = 0
        for attempt in range(max(1, retries)):
            hr = _com_call(
                self._out1,
                22,
                ctypes.c_uint32,
                [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                self._dev,
                ctypes.byref(self._dupl),
            )
            if hr == 0:
                return
            last_hr = hr
            # Transient mode-switch errors recover within ~50-200 ms
            if hr in (_E_ACCESSDENIED, _DXGI_ERROR_UNSUPPORTED, _DXGI_ERROR_SESSION_DISCONNECTED):
                if attempt + 1 < retries:
                    time.sleep(0.06)
                    continue
            break
        if last_hr == _E_ACCESSDENIED:
            raise RuntimeError(
                "DXGI Desktop Duplication returned E_ACCESSDENIED (0x80070005). "
                "Ensure Windows is unlocked on an active desktop session (not the lock screen or UAC prompt)."
            )
        raise RuntimeError(f"IDXGIOutput1::DuplicateOutput failed (HRESULT {last_hr:#010x}).")

    def sample_next_frame(
        self,
        screen_x: int,
        screen_y: int,
        *,
        timeout_ms: int = 16,
        require_present: bool = True,
    ) -> tuple[int, int, tuple[int, int, int]] | None:
        """Acquire the next desktop frame and return ``(last_present_qpc, accumulated_frames, (r, g, b))``."""
        if not self._dupl.value:
            self._create_duplication(retries=5)
        finfo = _DXGI_OUTDUPL_FRAME_INFO()
        res = ctypes.c_void_p()
        hr = _com_call(
            self._dupl,
            8,
            ctypes.c_uint32,
            [ctypes.c_uint, ctypes.POINTER(_DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(ctypes.c_void_p)],
            int(timeout_ms),
            ctypes.byref(finfo),
            ctypes.byref(res),
        )
        if hr == _DXGI_ERROR_WAIT_TIMEOUT:
            return None
        if hr == _DXGI_ERROR_ACCESS_LOST:
            self._create_duplication(retries=5)
            return None
        if hr != 0:
            raise RuntimeError(f"AcquireNextFrame failed (HRESULT {hr:#010x}).")

        try:
            qpc_ts = int(finfo.LastPresentTime)
            accum = int(finfo.AccumulatedFrames)
            if require_present and (qpc_ts <= 0 or accum <= 0):
                # Cursor-only or metadata-only update (no desktop present occurred)
                return None

            tex = ctypes.c_void_p()
            hr_q = _com_call(
                res,
                0,
                ctypes.c_uint32,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(self._iid_tex2d),
                ctypes.byref(tex),
            )
            if hr_q != 0:
                return None
            try:
                tex_desc = _D3D11_TEXTURE2D_DESC()
                _com_call(tex, 10, None, [ctypes.POINTER(_D3D11_TEXTURE2D_DESC)], ctypes.byref(tex_desc))
                tw = int(tex_desc.Width)
                th = int(tex_desc.Height)
                if tw <= 0 or th <= 0:
                    return None
                if int(tex_desc.Format) != self._staging_format:
                    self._ensure_staging_texture(int(tex_desc.Format))

                dl, dt, _dr, _db = self._desktop_rect
                ox = max(0, min(tw - 1, screen_x - dl))
                oy = max(0, min(th - 1, screen_y - dt))
                box = _D3D11_BOX(left=ox, top=oy, front=0, right=ox + 1, bottom=oy + 1, back=1)
                _com_call(
                    self._ctx,
                    46,
                    None,
                    [
                        ctypes.c_void_p,
                        ctypes.c_uint,
                        ctypes.c_uint,
                        ctypes.c_uint,
                        ctypes.c_uint,
                        ctypes.c_void_p,
                        ctypes.c_uint,
                        ctypes.POINTER(_D3D11_BOX),
                    ],
                    self._staging,
                    0,
                    0,
                    0,
                    0,
                    tex,
                    0,
                    ctypes.byref(box),
                )
                mapped = _D3D11_MAPPED_SUBRESOURCE()
                hr_m = _com_call(
                    self._ctx,
                    14,
                    ctypes.c_uint32,
                    [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(_D3D11_MAPPED_SUBRESOURCE)],
                    self._staging,
                    0,
                    1,  # D3D11_MAP_READ
                    0,
                    ctypes.byref(mapped),
                )
                if hr_m != 0:
                    return None
                try:
                    rgb = _decode_staging_pixel(int(mapped.pData), self._staging_format)
                finally:
                    _com_call(self._ctx, 15, None, [ctypes.c_void_p, ctypes.c_uint], self._staging, 0)
                return qpc_ts, accum, rgb
            finally:
                _com_release(tex)
        finally:
            _com_release(res)
            _com_call(self._dupl, 14, ctypes.c_uint32, [])

    def close(self) -> None:
        _com_release(self._staging)
        _com_release(self._dupl)
        _com_release(self._out1)
        _com_release(self._ctx)
        _com_release(self._dev)
        _com_release(self._output)
        _com_release(self._adapter)

    def __enter__(self) -> "DxgiVirtualPhotodiode":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


# =============================================================================
# Software Benchmark Data Models & Analysis
# =============================================================================


@dataclass
class SoftwareLatencyStats:
    """Distribution of automated software Input-to-Present measurements (ms)."""

    samples: int
    outliers_excluded: int
    avg_ms: float
    std_ms: float
    min_ms: float
    p1_ms: float
    p10_ms: float
    median_ms: float
    p90_ms: float
    p99_ms: float
    max_ms: float
    spread_10_90_ms: float
    raw_samples_ms: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SoftwareBenchEntry:
    """Single target/stage/backend configuration result from a software benchmark run."""

    target_kind: str
    target_label: str
    stage_preset: str
    stage_label: str
    display_mode: str
    gfx_backend: str
    mode: str  # "virtual_photodiode" or "pacing_only"
    latency: SoftwareLatencyStats | None
    dxgi_pacing: PresentTelemetrySummary | None
    presentmon: PresentTelemetrySummary | None
    cpu_time_s: float
    peak_ram_mib: float
    audit: AuditReport | None
    diagnostics: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_kind": self.target_kind,
            "target_label": self.target_label,
            "stage_preset": self.stage_preset,
            "stage_label": self.stage_label,
            "display_mode": self.display_mode,
            "gfx_backend": self.gfx_backend,
            "mode": self.mode,
            "latency": self.latency.to_dict() if self.latency else None,
            "dxgi_pacing": self.dxgi_pacing.to_dict() if self.dxgi_pacing else None,
            "presentmon": self.presentmon.to_dict() if self.presentmon else None,
            "cpu_time_s": self.cpu_time_s,
            "peak_ram_mib": self.peak_ram_mib,
            "audit": self.audit.to_dict() if self.audit else None,
            "diagnostics": self.diagnostics,
            "notes": self.notes,
            "error": self.error,
        }


@dataclass
class SoftwareBenchSuite:
    """Collection of software benchmark entries for side-by-side comparison."""

    tool_version: str
    created_at: str
    is_mock: bool
    entries: list[SoftwareBenchEntry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_version": self.tool_version,
            "created_at": self.created_at,
            "is_mock": self.is_mock,
            "entries": [e.to_dict() for e in self.entries],
            "notes": self.notes,
        }


def analyze_software_samples(samples_ms: Sequence[float]) -> SoftwareLatencyStats:
    """Compute outlier-filtered Input-to-Present statistics matching ``analysis.py``."""
    clean = sorted(float(x) for x in samples_ms if math.isfinite(x) and x >= 0.0)
    if not clean:
        return SoftwareLatencyStats(
            samples=0,
            outliers_excluded=0,
            avg_ms=0.0,
            std_ms=0.0,
            min_ms=0.0,
            p1_ms=0.0,
            p10_ms=0.0,
            median_ms=0.0,
            p90_ms=0.0,
            p99_ms=0.0,
            max_ms=0.0,
            spread_10_90_ms=0.0,
            raw_samples_ms=[],
        )
    med_raw = linear_quantile(clean, 0.50)
    filtered = [x for x in clean if abs(x - med_raw) <= OUTLIER_WINDOW_MS]
    outliers = len(clean) - len(filtered)
    if not filtered:
        filtered = clean
        outliers = 0
    avg = sum(filtered) / len(filtered)
    std = statistics.pstdev(filtered) if len(filtered) > 1 else 0.0
    p10 = linear_quantile(filtered, 0.10)
    p90 = linear_quantile(filtered, 0.90)
    return SoftwareLatencyStats(
        samples=len(filtered),
        outliers_excluded=outliers,
        avg_ms=avg,
        std_ms=std,
        min_ms=filtered[0],
        p1_ms=linear_quantile(filtered, 0.01),
        p10_ms=p10,
        median_ms=linear_quantile(filtered, 0.50),
        p90_ms=p90,
        p99_ms=linear_quantile(filtered, 0.99),
        max_ms=filtered[-1],
        spread_10_90_ms=p90 - p10,
        raw_samples_ms=[round(x, 3) for x in filtered],
    )


@dataclass
class BenchConfig:
    """Parameters for one automated software benchmark run."""

    install_kind: str = "brawl_online"
    stage_preset: str = DEFAULT_STAGE_PRESET
    display_mode: str = "borderless"  # "borderless", "windowed", "exclusive", or "inherit"
    gfx_backend: str = ""  # empty = keep target's configured backend
    num_flashes: int = 80
    pacing_only: bool = False
    pacing_duration_s: float = 15.0
    boot_timeout_s: float = 35.0
    warmup_s: float = 2.5
    presentmon_exe: Path | None = None
    mock: bool = False
    # Optional explicit path overrides
    dolphin_exe: Path | None = None
    launcher_dol: Path | None = None
    user_dir: Path | None = None
    brawl_iso: Path | None = None
    sd_raw: Path | None = None
    emissary_game_dir: Path | None = None
    online_user_dir: Path | None = None


def _build_mock_bench_entry(cfg: BenchConfig) -> SoftwareBenchEntry:
    """Deterministic synthetic benchmark entry for dry-run previews and unit tests."""
    preset = resolve_stage_preset(cfg.stage_preset)
    rng = random.Random(f"mock-{cfg.install_kind}-{preset.key}-{cfg.gfx_backend}-{cfg.display_mode}")
    base_map = {
        "emissary_recomp": 14.2,
        "brawl_online": 21.8,
        "brawlback": 24.1,
        "project_plus": 23.4,
    }
    base = base_map.get(cfg.install_kind, 22.5)
    if cfg.display_mode == "windowed":
        base += 6.2
    if preset.key in ("dream_land_hd", "pokemon_stadium_2", "final_destination_hd"):
        base += 0.9

    samples = [
        base + rng.uniform(-FRAME_MS / 2.0, FRAME_MS / 2.0) + rng.gauss(0.0, 0.35)
        for _ in range(max(10, cfg.num_flashes))
    ]
    lat = None if cfg.pacing_only else analyze_software_samples(samples)
    frame_times = [FRAME_MS + rng.gauss(0.0, 0.25 if cfg.install_kind == "emissary_recomp" else 0.45) for _ in range(420)]
    dxgi_pacing = compute_frame_pacing_summary(
        frame_times,
        source="dxgi_duplication",
        notes=["Synthetic mock DXGI frame pacing (no emulator launched)."],
    )
    pm_mode = (
        "Hardware: Legacy Flip"
        if cfg.display_mode == "exclusive"
        else ("Hardware: Independent Flip" if cfg.display_mode == "borderless" else "Composed: Flip")
    )
    pm = compute_frame_pacing_summary(
        frame_times,
        source="presentmon",
        gpu_render_ms=[0.9 + abs(rng.gauss(0.0, 0.2)) for _ in frame_times],
        present_api_ms=[0.2 + abs(rng.gauss(0.0, 0.05)) for _ in frame_times],
        display_latency_ms=[3.8 + abs(rng.gauss(0.0, 0.8)) for _ in frame_times],
        present_modes={pm_mode: len(frame_times)},
        notes=["Synthetic mock PresentMon ETW telemetry."],
    )
    label_map = {
        "brawl_online": "Brawl Online Dolphin (Mock)",
        "emissary_recomp": "EmissaryRecomp (Mock)",
        "brawlback": "Brawlback Dolphin (Mock)",
        "project_plus": "Project+ Dolphin (Mock)",
    }
    return SoftwareBenchEntry(
        target_kind=cfg.install_kind,
        target_label=label_map.get(cfg.install_kind, cfg.install_kind),
        stage_preset=preset.key,
        stage_label=preset.label,
        display_mode=cfg.display_mode,
        gfx_backend=cfg.gfx_backend or ("Vulkan" if cfg.install_kind in ("brawlback", "emissary_recomp") else "D3D"),
        mode="pacing_only" if cfg.pacing_only else "virtual_photodiode",
        latency=lat,
        dxgi_pacing=dxgi_pacing,
        presentmon=pm,
        cpu_time_s=round(rng.uniform(3.5, 9.5), 2),
        peak_ram_mib=round(rng.uniform(420.0, 880.0), 1),
        audit=None,
        diagnostics=present_telemetry_diagnostics(pm),
        notes=["Synthetic mock benchmark entry (no emulator or USB device opened)."],
    )


def _normalize_emissary_backend(raw: str) -> str:
    """Validate and normalize ``--backends`` values for EmissaryRecomp ``Config.toml``."""
    tok = raw.strip().lower()
    if not tok:
        return ""
    mapping = {
        "auto": "auto",
        "vulkan": "vulkan",
        "vk": "vulkan",
        "d3d12": "d3d12",
        "direct3d12": "d3d12",
        "dx12": "d3d12",
        "metal": "metal",
    }
    if tok in mapping:
        return mapping[tok]
    raise ValueError(
        f"Unsupported EmissaryRecomp graphics_api {raw!r}; EmissaryRecomp supports 'vulkan', 'd3d12', 'auto' (and 'metal' on macOS)."
    )


def run_software_benchmark(
    cfg: BenchConfig,
    *,
    log: Callable[[str], None] = print,
) -> SoftwareBenchEntry:
    """Execute one automated software benchmark (virtual photodiode + pacing + optional PresentMon)."""
    if cfg.display_mode not in ("borderless", "windowed", "exclusive", "inherit"):
        raise ValueError(
            f"Unsupported display_mode {cfg.display_mode!r}; expected borderless, windowed, exclusive, or inherit."
        )
    if cfg.display_mode == "exclusive" and not cfg.pacing_only:
        raise ValueError(
            "display_mode='exclusive' requires pacing_only=True (DXGI Desktop Duplication cannot sample pixels "
            "in Exclusive Fullscreen; use borderless or windowed for virtual-photodiode runs)."
        )

    if cfg.mock:
        log(f"[mock] Generating synthetic software bench entry for {cfg.install_kind} ({cfg.stage_preset})...")
        return _build_mock_bench_entry(cfg)

    if os.name != "nt":
        raise RuntimeError("Automated DXGI software benchmarking currently requires Windows.")

    # Deferred import from runner avoids circular import at module load
    from .runner import (
        RunOptions,
        _set_toml_values,
        _update_ini_file,
        prepare_isolated_emissary_dir,
        prepare_isolated_user_dir,
        resolve_install,
    )

    preset = resolve_stage_preset(cfg.stage_preset)
    opts = RunOptions(
        dolphin_exe=cfg.dolphin_exe,
        launcher_dol=cfg.launcher_dol,
        user_dir=cfg.user_dir,
        brawl_iso=cfg.brawl_iso,
        sd_raw=cfg.sd_raw,
        emissary_game_dir=cfg.emissary_game_dir,
        online_user_dir=cfg.online_user_dir,
        install_kind=cfg.install_kind,
        stage_preset=preset.key,
    )
    install = resolve_install(opts)
    is_emissary = install.kind == "emissary_recomp"

    em_backend_override = ""
    if is_emissary and cfg.gfx_backend.strip():
        em_backend_override = _normalize_emissary_backend(cfg.gfx_backend)

    # Validate paths (including UserData/Codes/RSBE01.gct for Emissary before setting up temp dir)
    if is_emissary:
        missing = [
            n
            for n, ok in (
                ("EmissaryRecomp executable", bool(install.dolphin_exe and install.dolphin_exe.is_file())),
                ("EmissaryRecomp UserData", bool(install.user_dir and install.user_dir.is_dir())),
                (
                    "EmissaryRecomp UserData/Codes/RSBE01.gct",
                    bool(install.user_dir and (install.user_dir / "Codes" / "RSBE01.gct").is_file()),
                ),
                ("Brawl disc image or game/DATA", bool(install.emissary_game_dir and install.emissary_game_dir.exists())),
                ("sd.raw", bool(install.sd_raw and install.sd_raw.is_file())),
            )
            if not ok
        ]
        if missing:
            raise FileNotFoundError(f"Cannot benchmark EmissaryRecomp - missing: {', '.join(missing)}.")
    else:
        missing = [
            n
            for n, ok in (
                ("Dolphin executable", bool(install.dolphin_exe and install.dolphin_exe.is_file())),
                ("Project+ Launcher .dol", bool(install.launcher_dol and install.launcher_dol.is_file())),
                ("Brawl ISO", bool(install.brawl_iso and install.brawl_iso.is_file())),
                ("sd.raw", bool(install.sd_raw and install.sd_raw.is_file())),
            )
            if not ok
        ]
        if missing:
            raise FileNotFoundError(f"Cannot benchmark {install.kind} - missing: {', '.join(missing)}.")

    # Audit user config (read-only)
    audit: AuditReport | None = None
    if install.user_dir is not None and install.user_dir.is_dir():
        if is_emissary:
            audit = audit_emissary_setup(
                install.user_dir,
                emissary_version=install.version,
                emissary_game_dir=install.emissary_game_dir,
                online_user_dir=install.online_user_dir,
                launcher_settings_path=install.launcher_settings_path,
            )
        else:
            audit = audit_dolphin_setup(
                install.user_dir,
                install_kind=install.kind,
                dolphin_version=install.version,
                launcher_settings_path=install.launcher_settings_path,
            )

    if install.kind == "brawl_online":
        target_label = f"Brawl Online Dolphin {install.version}".strip()
    elif install.kind == "brawlback":
        target_label = f"Brawlback Dolphin {install.version}".strip()
    elif install.kind == "emissary_recomp":
        target_label = f"EmissaryRecomp {install.version}".strip()
    else:
        target_label = "Project+ Dolphin"

    eff_backend = (
        (em_backend_override if is_emissary else cfg.gfx_backend.strip())
        or (audit.gfx_backend if audit else "")
    )
    notes: list[str] = [
        f"Stage preset: {preset.label} (stage {preset.stage_id:#04x}, ASL {preset.asl_mask:#06x}).",
        "Software Input-to-Present benchmark via SendInput virtual pad + DXGI Desktop Duplication "
        "(excludes physical USB GCAdapter polling and monitor hardware scanout/pixel response).",
    ]

    tmp_prefix = "pplus-bench-em-" if is_emissary else "pplus-bench-"
    with tempfile.TemporaryDirectory(prefix=tmp_prefix, ignore_cleanup_errors=True) as td:
        tmp_root = Path(td)
        launch_cwd: str | None = None
        launch_env = dict(os.environ)
        launch_env["SDL_JOYSTICK_HIDAPI_GAMECUBE"] = "0"
        launch_env["SDL_JOYSTICK_HIDAPI"] = "0"

        if is_emissary:
            assert install.dolphin_exe and install.user_dir and install.emissary_game_dir and install.sd_raw
            exe_path, recomp_dir, env_ov = prepare_isolated_emissary_dir(
                install.dolphin_exe,
                install.user_dir,
                tmp_root,
                emissary_game_dir=install.emissary_game_dir,
                sd_raw=install.sd_raw,
                stage_preset=preset.key,
                use_real_adapter=False,
                auto_boot=True,
                suppress_pause=True,
            )
            launch_env.update(env_ov)
            ud = recomp_dir / "UserData"
            # Write Aurora KBND v3 virtual keyboard bindings for Port 1 (A=X key, X=C key)
            (ud / "keyboard_bindings.dat").write_bytes(build_emissary_keyboard_bindings_dat())
            # Mute audio and apply requested display_mode / graphics_api cleanly in isolated Config.toml
            cfg_toml = ud / "Config.toml"
            toml_text = cfg_toml.read_text(encoding="utf-8-sig", errors="replace") if cfg_toml.is_file() else ""
            toml_updates: dict[str, dict[str, str]] = {"audio": {"muted": "true"}}
            video_updates: dict[str, str] = {}
            if cfg.display_mode in ("borderless", "windowed", "exclusive"):
                video_updates["display_mode"] = json.dumps(cfg.display_mode)
            if em_backend_override:
                video_updates["graphics_api"] = json.dumps(em_backend_override)
            if video_updates:
                toml_updates["video"] = video_updates
            cfg_toml.write_text(_set_toml_values(toml_text, toml_updates), encoding="utf-8", newline="\n")
            launch_cmd = [str(exe_path)]
            launch_cwd = str(recomp_dir)
        else:
            assert install.dolphin_exe and install.launcher_dol and install.brawl_iso and install.sd_raw
            bb_gfx: str | None = None
            bb_fs: bool | None = None
            bb_ir: int | None = None
            bb_ar: int | None = None
            if install.kind == "brawlback":
                bb_settings = read_brawlback_client_settings(install.launcher_settings_path)
                norm_vb = normalize_brawlback_backend(bb_settings.get("videoBackend"))
                if norm_vb is not None:
                    bb_gfx = norm_vb
                elif install.user_dir is None or not _ini_get(
                    parse_ini(install.user_dir / "Config" / "Dolphin.ini"),
                    "Core",
                    "GFXBackend",
                ).strip():
                    bb_gfx = "Vulkan"
                if "startFullscreen" in bb_settings:
                    bb_fs = bool(bb_settings["startFullscreen"])
                if "internalResolution" in bb_settings:
                    bb_ir = int(bb_settings["internalResolution"])
                if "aspectRatio" in bb_settings:
                    bb_ar = int(bb_settings["aspectRatio"])
            if cfg.gfx_backend.strip():
                bb_gfx = cfg.gfx_backend.strip()
                eff_backend = bb_gfx

            tmp_user = tmp_root / "User"
            prepare_isolated_user_dir(
                install.user_dir,
                tmp_user,
                launcher_dol=install.launcher_dol,
                brawl_iso=install.brawl_iso,
                sd_raw=install.sd_raw,
                stage_preset=preset.key,
                use_real_adapter=False,
                auto_boot=True,
                suppress_pause=True,
                gfx_backend=bb_gfx,
                fullscreen=bb_fs,
                internal_resolution=bb_ir,
                aspect_ratio=bb_ar,
            )
            # Configure virtual keyboard pad (Port 1: A='X', X='C'), background input, mute audio,
            # and requested display mode inside isolated temp config.
            d_updates: dict[str, dict[str, str]] = {
                "DSP": {"Volume": "0"},
                "Input": {"BackgroundInput": "True"},
            }
            g_updates: dict[str, dict[str, str]] = {}
            if cfg.display_mode == "borderless":
                d_updates["Display"] = {"Fullscreen": "True", "RenderToMain": "False"}
                g_updates["Settings"] = {"BorderlessFullscreen": "True"}
            elif cfg.display_mode == "exclusive":
                d_updates["Display"] = {"Fullscreen": "True", "RenderToMain": "False"}
                g_updates["Settings"] = {"BorderlessFullscreen": "False"}
            elif cfg.display_mode == "windowed":
                d_updates["Display"] = {
                    "Fullscreen": "False",
                    "RenderToMain": "False",
                    "RenderWindowWidth": "960",
                    "RenderWindowHeight": "540",
                }
            _update_ini_file(tmp_user / "Config" / "Dolphin.ini", d_updates)
            if g_updates:
                _update_ini_file(tmp_user / "Config" / "GFX.ini", g_updates)
            (tmp_user / "Config" / "GCPadNew.ini").write_text(
                "[GCPad1]\n"
                "Device = DInput/0/Keyboard Mouse\n"
                "Buttons/A = `X`\n"
                "Buttons/X = `C`\n"
                "Options/Background Input = True\n"
                "[GCPad2]\n"
                "Device = DInput/0/Keyboard Mouse\n",
                encoding="utf-8",
                newline="\n",
            )
            launch_cmd = [
                str(install.dolphin_exe),
                "-u",
                str(tmp_user),
                "-b",
                "-e",
                str(install.launcher_dol),
            ]

        log(
            f"Launching {target_label} (stage={preset.label}, display={cfg.display_mode}, "
            f"backend={eff_backend or 'default'})..."
        )
        _enable_dpi_awareness()
        winmm = _win32()["winmm"]
        timer_started = False
        proc: subprocess.Popen[bytes] | None = None
        pm_rec: PresentMonRecorder | None = None
        cpu_s = 0.0
        peak_mib = 0.0
        latency_stats: SoftwareLatencyStats | None = None
        dxgi_pacing: PresentTelemetrySummary | None = None
        presentmon_summary: PresentTelemetrySummary | None = None
        err_msg = ""

        try:
            # Raise Windows timer resolution to 1 ms for accurate sub-frame phase jitter
            timer_started = winmm.timeBeginPeriod(1) == 0
            proc = subprocess.Popen(launch_cmd, cwd=launch_cwd, env=launch_env)
            pm_rec = PresentMonRecorder(
                presentmon_exe=cfg.presentmon_exe,
                skip_initial_seconds=max(4.0, cfg.warmup_s + 2.0),
            )
            pm_started = pm_rec.start(proc.pid)
            if pm_started:
                log(f"  {pm_rec.status_message}")
            elif pm_rec.status_message:
                notes.append(pm_rec.status_message)
                if cfg.presentmon_exe is not None or pm_rec.exe is not None:
                    log(f"  Telemetry: {pm_rec.status_message}")

            # 1. Wait for render window to appear
            t_boot = time.monotonic()
            win_info: tuple[int, tuple[int, int, int, int]] | None = None
            while time.monotonic() - t_boot < cfg.boot_timeout_s:
                if proc.poll() is not None:
                    raise RuntimeError(f"{target_label} exited unexpectedly during boot (rc={proc.returncode}).")
                win_info = _find_process_render_window(proc.pid)
                if win_info is not None:
                    break
                time.sleep(0.2)
            if win_info is None:
                raise RuntimeError(f"Timed out waiting for {target_label} render window.")

            hwnd, rect = win_info
            _focus_window(hwnd)
            _move_cursor_away(rect)

            def _probe_candidates(r: tuple[int, int, int, int]) -> list[tuple[int, int]]:
                w = max(1, r[2] - r[0])
                h = max(1, r[3] - r[1])
                mid_x = (r[0] + r[2]) // 2
                mid_y = (r[1] + r[3]) // 2
                return [
                    # 1. Top unobstructed white/black strip (16:9, 16:10, 21:9, native/pillarboxed 4:3)
                    (mid_x, r[1] + max(8, (h * 2) // 25)),
                    # 2. Left unobstructed band at 50% height (covers 16:9 letterboxed on 4:3 / 5:4 / 3:2)
                    (r[0] + max(16, w // 6), mid_y),
                    # 3. Lower top strip fallback for tall 5:4 letterboxing (top bar ~14.8%)
                    (mid_x, r[1] + max(12, (h * 9) // 50)),
                ]

            cands = _probe_candidates(rect)
            cand_idx = 0
            cx, cy = cands[0]
            freq = _qpc_freq()

            if cfg.pacing_only:
                log(f"  Window ready ({rect[2]-rect[0]}x{rect[3]-rect[1]}); recording pacing for {cfg.pacing_duration_s:.1f}s...")
                # Optional DXGI pacing capture in pacing-only mode when desktop duplication is accessible
                frame_deltas: list[float] = []
                last_qpc = 0
                try:
                    with DxgiVirtualPhotodiode(hwnd) as dupl:
                        time.sleep(cfg.warmup_s)
                        last_qpc = 0
                        t_end = time.monotonic() + cfg.pacing_duration_s
                        while time.monotonic() < t_end:
                            if proc.poll() is not None:
                                break
                            sample = dupl.sample_next_frame(cx, cy, timeout_ms=25)
                            if sample is not None:
                                qpc_ts, accum, _ = sample
                                if qpc_ts > 0:
                                    if accum == 1 and last_qpc > 0 and qpc_ts > last_qpc:
                                        dt_ms = (qpc_ts - last_qpc) * 1000.0 / freq
                                        if 0.2 <= dt_ms <= 500.0:
                                            frame_deltas.append(dt_ms)
                                    last_qpc = qpc_ts
                except RuntimeError as exc:
                    notes.append(f"DXGI pacing observer unavailable ({exc}); relying on PresentMon if attached.")
                    time.sleep(cfg.warmup_s + cfg.pacing_duration_s)
                if frame_deltas:
                    dxgi_pacing = compute_frame_pacing_summary(frame_deltas, source="dxgi_duplication")
            else:
                # 2. Virtual Photodiode mode: wait for solid white quad + verify A->Black handshake
                with DxgiVirtualPhotodiode(hwnd) as dupl:
                    log(f"  DXGI output {dupl.output_name} ready; waiting for solid white match start...")
                    boot_confirmed = False
                    white_streak = 0
                    while time.monotonic() - t_boot < cfg.boot_timeout_s:
                        if proc.poll() is not None:
                            raise RuntimeError(f"{target_label} exited before reaching match (rc={proc.returncode}).")
                        # Refresh window rect in case it resized into fullscreen/borderless
                        wi = _find_process_render_window(proc.pid)
                        if wi is not None:
                            hwnd, rect = wi
                            cands = _probe_candidates(rect)
                        cx, cy = cands[cand_idx % len(cands)]
                        sample = dupl.sample_next_frame(cx, cy, timeout_ms=50)
                        if sample is not None:
                            _, _, (r, g, b) = sample
                            luma = (r + g + b) // 3
                            if luma >= 235:
                                white_streak += 1
                                if white_streak >= 3:
                                    # Confirm responsive lag-test payload (rejects white boot fades / occluding windows)
                                    _focus_window(hwnd)
                                    _move_cursor_away(rect)
                                    if not _send_scancode(WIN_SCANCODE_X, key_up=False):
                                        raise RuntimeError(
                                            "Win32 SendInput was blocked (likely UIPI elevation mismatch; "
                                            "do not run the target emulator elevated while the benchmark is non-elevated)."
                                        )
                                    verify_end = time.monotonic() + 1.2
                                    saw_black_ack = False
                                    while time.monotonic() < verify_end:
                                        s_ack = dupl.sample_next_frame(cx, cy, timeout_ms=16)
                                        if s_ack is not None:
                                            _, _, (ar, ag, ab) = s_ack
                                            if (ar + ag + ab) // 3 <= 20:
                                                saw_black_ack = True
                                                break
                                    _send_scancode(WIN_SCANCODE_X, key_up=True)
                                    if saw_black_ack:
                                        boot_confirmed = True
                                        break
                                    white_streak = 0
                                    cand_idx = (cand_idx + 1) % len(cands)
                            else:
                                white_streak = 0
                                cand_idx = (cand_idx + 1) % len(cands)
                    if not boot_confirmed:
                        raise RuntimeError(
                            f"Timed out after {cfg.boot_timeout_s:.0f}s waiting for responsive solid white lag-test screen."
                        )

                    frame_deltas = []
                    last_present_qpc = 0

                    def _record_present(qpc_ts: int, accum_frames: int) -> None:
                        nonlocal last_present_qpc
                        if qpc_ts > 0:
                            # Record only uncoalesced single-frame steps (never multi-frame sleep gaps)
                            if accum_frames == 1 and last_present_qpc > 0 and qpc_ts > last_present_qpc:
                                dt_ms = (qpc_ts - last_present_qpc) * 1000.0 / freq
                                if 0.2 <= dt_ms <= 500.0:
                                    frame_deltas.append(dt_ms)
                            last_present_qpc = qpc_ts

                    # Continuous steady-state frame-pacing capture during warmup (no intentional sleeps!)
                    if cfg.warmup_s > 0.0:
                        log(f"  Match active (payload handshake verified); recording {cfg.warmup_s:.1f}s steady-state pacing...")
                        t_warm_end = time.monotonic() + cfg.warmup_s
                        while time.monotonic() < t_warm_end:
                            if proc.poll() is not None:
                                break
                            s_w = dupl.sample_next_frame(cx, cy, timeout_ms=20)
                            if s_w is not None:
                                _record_present(s_w[0], s_w[1])

                    log(f"  Running {cfg.num_flashes} automated Black -> White Input-to-Present cycles...")
                    rng = random.Random()
                    lat_samples: list[float] = []
                    consecutive_black_fails = 0
                    sendinput_blocked = False

                    for cycle in range(cfg.num_flashes):
                        if proc.poll() is not None:
                            break
                        # Step A: Drive screen pure black via GC Button A (scan code X)
                        if not _send_scancode(WIN_SCANCODE_X, key_up=False):
                            sendinput_blocked = True
                            break
                        saw_black = False
                        t_dead = time.monotonic() + 1.0
                        while time.monotonic() < t_dead:
                            s = dupl.sample_next_frame(cx, cy, timeout_ms=10)
                            if s is not None:
                                ts, accum, (r, g, b) = s
                                _record_present(ts, accum)
                                if (r + g + b) // 3 <= 20:
                                    saw_black = True
                                    break
                        _send_scancode(WIN_SCANCODE_X, key_up=True)
                        if not saw_black:
                            consecutive_black_fails += 1
                            if consecutive_black_fails == 5:
                                _focus_window(hwnd)
                            elif consecutive_black_fails >= 10:
                                notes.append("Aborted flash loop after 10 consecutive unacknowledged Black inputs (lost focus or occluded).")
                                break
                            continue
                        consecutive_black_fails = 0

                        # Step B: Settle + uniform random sub-frame phase jitter U(0, 16.683 ms)
                        # Reset pacing anchor across intentional sleep so coalesced frames never create fake hitches
                        last_present_qpc = 0
                        jitter_ms = rng.uniform(0.0, FRAME_MS)
                        _qpc_sleep_ms(35.0 + jitter_ms, freq)

                        # Drain any stale queued desktop frame immediately before triggering White
                        for _ in range(3):
                            s_drain = dupl.sample_next_frame(cx, cy, timeout_ms=0, require_present=False)
                            if s_drain is None:
                                break
                        last_present_qpc = 0

                        # Step C: Timestamp QPC + inject GC Button X (scan code C) -> wait for pure white
                        t_in = _qpc_now()
                        if not _send_scancode(WIN_SCANCODE_C, key_up=False):
                            sendinput_blocked = True
                            break
                        t_dead = time.monotonic() + 1.0
                        while time.monotonic() < t_dead:
                            s = dupl.sample_next_frame(cx, cy, timeout_ms=8)
                            if s is not None:
                                ts, accum, (r, g, b) = s
                                _record_present(ts, accum)
                                # Strictly ignore frames presented before SendInput fired
                                if ts < t_in:
                                    continue
                                if (r + g + b) // 3 >= 235:
                                    lat_ms = (ts - t_in) * 1000.0 / freq
                                    if 0.0 <= lat_ms <= 250.0:
                                        lat_samples.append(lat_ms)
                                    break
                        _send_scancode(WIN_SCANCODE_C, key_up=True)
                        last_present_qpc = 0
                        _qpc_sleep_ms(12.0, freq)

                        if (cycle + 1) % 25 == 0:
                            log(f"    completed {cycle + 1}/{cfg.num_flashes} flashes (captured={len(lat_samples)})...")

                    latency_stats = analyze_software_samples(lat_samples)
                    if frame_deltas:
                        dxgi_pacing = compute_frame_pacing_summary(frame_deltas, source="dxgi_duplication")
                    if sendinput_blocked:
                        err_msg = (
                            "Win32 SendInput was blocked mid-run (check UIPI elevation or foreground lock)."
                        )
                    elif latency_stats.samples == 0:
                        err_msg = (
                            "Captured 0 Black -> White flips. Verify the emulator window remained focused "
                            "and non-occluded in borderless/windowed mode."
                        )
        except Exception as exc:
            err_msg = str(exc)
            log(f"  ERROR: {err_msg}")
        finally:
            # Always release virtual keys so host keyboard is never left stuck
            _send_scancode(WIN_SCANCODE_X, key_up=True)
            _send_scancode(WIN_SCANCODE_C, key_up=True)
            if proc is not None:
                cpu_s, peak_mib = _read_process_resource_usage(proc.pid)
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
            if pm_rec is not None:
                try:
                    presentmon_summary = pm_rec.stop_and_parse()
                except Exception as exc:
                    log(f"  Warning: PresentMon teardown error ({exc}).")
            if timer_started:
                winmm.timeEndPeriod(1)

        diags: list[dict[str, str]] = []
        if presentmon_summary is not None:
            diags.extend(present_telemetry_diagnostics(presentmon_summary))
        elif dxgi_pacing is not None:
            diags.extend(present_telemetry_diagnostics(dxgi_pacing))

        if latency_stats is not None and latency_stats.samples > 0:
            log(
                f"  Result: Input->Present avg={latency_stats.avg_ms:.2f} ms "
                f"(med={latency_stats.median_ms:.2f}, p10={latency_stats.p10_ms:.2f}, "
                f"p90={latency_stats.p90_ms:.2f}, p99={latency_stats.p99_ms:.2f}, n={latency_stats.samples})"
            )

        return SoftwareBenchEntry(
            target_kind=install.kind,
            target_label=target_label,
            stage_preset=preset.key,
            stage_label=preset.label,
            display_mode=cfg.display_mode,
            gfx_backend=eff_backend or "default",
            mode="pacing_only" if cfg.pacing_only else "virtual_photodiode",
            latency=latency_stats,
            dxgi_pacing=dxgi_pacing,
            presentmon=presentmon_summary,
            cpu_time_s=round(cpu_s, 2),
            peak_ram_mib=round(peak_mib, 1),
            audit=audit,
            diagnostics=diags,
            notes=notes,
            error=err_msg,
        )


def run_benchmark_matrix(
    configs: Sequence[BenchConfig],
    *,
    output_dir: Path = Path("lag-test-results"),
    log: Callable[[str], None] = print,
) -> tuple[SoftwareBenchSuite, Path, Path]:
    """Run one or more automated software benchmarks and save comparison JSON + HTML."""
    from . import __version__
    from .runner import unique_output_stem

    entries: list[SoftwareBenchEntry] = []
    is_mock = all(c.mock for c in configs) if configs else False
    for idx, cfg in enumerate(configs, 1):
        log(f"\n[{idx}/{len(configs)}] Target={cfg.install_kind} | Stage={cfg.stage_preset} | Display={cfg.display_mode}")
        try:
            entry = run_software_benchmark(cfg, log=log)
        except Exception as exc:
            preset = resolve_stage_preset(cfg.stage_preset)
            entry = SoftwareBenchEntry(
                target_kind=cfg.install_kind,
                target_label=cfg.install_kind,
                stage_preset=preset.key,
                stage_label=preset.label,
                display_mode=cfg.display_mode,
                gfx_backend=cfg.gfx_backend or "default",
                mode="pacing_only" if cfg.pacing_only else "virtual_photodiode",
                latency=None,
                dxgi_pacing=None,
                presentmon=None,
                cpu_time_s=0.0,
                peak_ram_mib=0.0,
                audit=None,
                error=str(exc),
            )
            log(f"  FAILED: {exc}")
        entries.append(entry)

    suite = SoftwareBenchSuite(
        tool_version=__version__,
        created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        is_mock=is_mock,
        entries=entries,
        notes=[
            "Software Input-to-Present timings isolate emulator, pad-queue, render, XFB, VSync, "
            "interpolation, and OS presentation deltas across targets on the same host. Anchor "
            "absolute wall-clock totals (including monitor scanout and pixel response) with a "
            "physical Lossless Adapter photodiode run.",
        ],
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H-%M-%S")
    stem = unique_output_stem(output_dir, f"pplus-bench-{stamp}")
    json_path = output_dir / f"{stem}.json"
    html_path = output_dir / f"{stem}.html"
    json_path.write_text(json.dumps(suite.to_dict(), indent=2, allow_nan=False), encoding="utf-8")
    html_path.write_text(render_bench_html_report(suite), encoding="utf-8")
    log(f"\nSaved Bench JSON: {json_path}")
    log(f"Saved Bench HTML: {html_path}")
    return suite, json_path, html_path


def render_bench_html_report(suite: SoftwareBenchSuite) -> str:
    """Generate a self-contained dark-mode comparison HTML report for a benchmark matrix."""
    esc = html.escape
    valid_avgs = [
        e.latency.avg_ms
        for e in suite.entries
        if e.latency is not None and e.latency.samples > 0 and not e.error
    ]
    fastest_ms = min(valid_avgs) if valid_avgs else None
    max_bar_ms = max(valid_avgs) if valid_avgs else 1.0

    rows_html: list[str] = []
    bars_html: list[str] = []
    diag_rows: list[str] = []
    entry_notes_li: list[str] = []
    badge_map = {"pass": "ok", "info": "info", "warn": "warn", "fail": "fail"}

    for e in suite.entries:
        pacing = e.presentmon or e.dxgi_pacing
        if e.error:
            rows_html.append(
                f"<tr><td><strong>{esc(e.target_label)}</strong></td>"
                f"<td>{esc(e.stage_label)}</td><td><code>{esc(e.gfx_backend)}</code> / {esc(e.display_mode)}</td>"
                f"<td colspan='9' style='color:#fca5a5;'>ERROR: {esc(e.error)}</td></tr>"
            )
            continue

        if e.latency is not None and e.latency.samples > 0:
            avg_s = f"<strong>{e.latency.avg_ms:.2f} ms</strong>"
            med_s = f"{e.latency.median_ms:.2f} ms"
            p10_90 = f"{e.latency.p10_ms:.1f} to {e.latency.p90_ms:.1f} ms"
            p99_s = f"{e.latency.p99_ms:.2f} ms"
            if fastest_ms is not None:
                d = e.latency.avg_ms - fastest_ms
                delta_s = "Baseline" if abs(d) < 0.05 else f"+{d:.2f} ms"
            else:
                delta_s = "--"
            pct = max(0.0, min(100.0, (e.latency.avg_ms / max(max_bar_ms, 1.0)) * 100.0))
            bars_html.append(
                f"<div class='bar-row'>"
                f"<div class='bar-lbl'>{esc(e.target_label)} ({esc(e.stage_label)}, {esc(e.gfx_backend)})</div>"
                f"<div class='bar-track'><div class='bar-fill' style='width:{pct:.1f}%'></div></div>"
                f"<div class='bar-val'>{e.latency.avg_ms:.2f} ms (med {e.latency.median_ms:.2f}, n={e.latency.samples})</div>"
                f"</div>"
            )
        else:
            avg_s = med_s = p10_90 = p99_s = delta_s = "n/a"

        fps_s = f"{pacing.avg_fps:.1f} / {pacing.fps_1pct_low:.1f}" if pacing else "n/a"
        p99_ft = f"{pacing.frame_time_p99_ms:.2f} ms ({pacing.stutters_over_25ms} >25ms)" if pacing else "n/a"
        gpu_s = (
            f"{pacing.gpu_render_avg_ms:.2f} ms"
            if (pacing and pacing.gpu_render_avg_ms is not None)
            else "n/a"
        )
        disp_lbl = (pacing.display_latency_label if pacing else "Queue") or "Queue"
        disp_s = (
            f"{pacing.display_latency_avg_ms:.2f} ms"
            if (pacing and pacing.display_latency_avg_ms is not None)
            else "n/a"
        )
        pm_s = (pacing.primary_present_mode if pacing else "") or ("DXGI" if pacing else "n/a")
        res_s = f"{e.cpu_time_s:.1f}s / {e.peak_ram_mib:.0f} MiB" if (e.cpu_time_s > 0 or e.peak_ram_mib > 0) else "n/a"
        rows_html.append(
            f"<tr>"
            f"<td><strong>{esc(e.target_label)}</strong></td>"
            f"<td>{esc(e.stage_label)}</td>"
            f"<td><code>{esc(e.gfx_backend)}</code> / {esc(e.display_mode)}</td>"
            f"<td class='num'>{avg_s}</td>"
            f"<td class='num'>{delta_s}</td>"
            f"<td class='num'>{med_s}</td>"
            f"<td class='num'>{p10_90}</td>"
            f"<td class='num'>{p99_s}</td>"
            f"<td class='num'>{fps_s}</td>"
            f"<td class='num'>{p99_ft}</td>"
            f"<td class='num'>{res_s}</td>"
            f"<td>{esc(pm_s)}<div class='sub'>GPU {gpu_s} | {esc(disp_lbl)} {disp_s}</div></td>"
            f"</tr>"
        )
        for d in e.diagnostics:
            sev = str(d.get("severity") or "info").lower()
            diag_rows.append(
                f"<tr><td>{esc(e.target_label)} ({esc(e.stage_label)})</td>"
                f"<td><span class='badge {badge_map.get(sev, 'info')}'>{esc(sev.upper())}</span></td>"
                f"<td><strong>{esc(str(d.get('title') or ''))}</strong></td>"
                f"<td>{esc(str(d.get('detail') or ''))}</td></tr>"
            )
        for note in e.notes:
            entry_notes_li.append(f"<li><strong>{esc(e.target_label)}:</strong> {esc(note)}</li>")

    notes_li = "".join(f"<li>{esc(n)}</li>" for n in suite.notes) + "".join(entry_notes_li)
    bars_section = (
        f"<h2>Input-to-Present Latency Comparison</h2><div class='bars'>{''.join(bars_html)}</div>"
        if bars_html
        else ""
    )
    diag_section = (
        "<h2>Frame Pacing &amp; Flip Diagnostics</h2>"
        "<table><thead><tr><th>Target</th><th>Status</th><th>Finding</th><th>Details</th></tr></thead>"
        f"<tbody>{''.join(diag_rows)}</tbody></table>"
        if diag_rows
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Project+ Software Benchmark Comparison</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #020617; color: #e2e8f0; margin: 0; padding: 28px; line-height: 1.5; }}
    .wrap {{ max-width: 1320px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; font-size: 1.65rem; color: #f8fafc; }}
    h2 {{ margin: 26px 0 10px; font-size: 1.12rem; color: #cbd5e1; border-bottom: 1px solid #1e293b; padding-bottom: 6px; }}
    .muted {{ color: #94a3b8; font-size: 0.9rem; }}
    .sub {{ color: #94a3b8; font-size: 0.78rem; }}
    table {{ width: 100%; border-collapse: collapse; margin: 12px 0 20px; font-size: 0.87rem; background: #0f172a; border-radius: 8px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid #1e293b; vertical-align: top; }}
    th {{ background: #1e293b; color: #cbd5e1; font-weight: 600; font-size: 0.8rem; text-transform: uppercase; }}
    td.num, th.num {{ font-family: Consolas, ui-monospace, monospace; text-align: right; font-variant-numeric: tabular-nums; }}
    code {{ background: #1e293b; padding: 1px 5px; border-radius: 4px; font-size: 0.85em; }}
    .badge {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 0.72rem; font-weight: 700; letter-spacing: 0.04em; }}
    .badge.ok {{ background: rgba(16,185,129,0.18); color: #34d399; }}
    .badge.info {{ background: rgba(56,189,248,0.18); color: #38bdf8; }}
    .badge.warn {{ background: rgba(245,158,11,0.18); color: #fbbf24; }}
    .badge.fail {{ background: rgba(248,113,113,0.18); color: #fca5a5; }}
    .bars {{ display: flex; flex-direction: column; gap: 10px; background: #0f172a; border: 1px solid #1e293b; border-radius: 10px; padding: 16px; }}
    .bar-row {{ display: grid; grid-template-columns: 300px 1fr 220px; gap: 12px; align-items: center; }}
    .bar-lbl {{ font-size: 0.86rem; color: #e2e8f0; font-weight: 600; }}
    .bar-track {{ height: 18px; background: #020617; border: 1px solid #1e293b; border-radius: 5px; overflow: hidden; }}
    .bar-fill {{ height: 100%; background: linear-gradient(90deg, #0891b2, #22d3ee); }}
    .bar-val {{ font-family: Consolas, ui-monospace, monospace; font-size: 0.83rem; color: #38bdf8; text-align: right; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Project+ Software Benchmark Comparison</h1>
    <div class="muted">Generated {esc(suite.created_at)} | Tool v{esc(suite.tool_version)}{" | MOCK PREVIEW" if suite.is_mock else ""}</div>
    {bars_section}
    <h2>Matrix Results</h2>
    <table>
      <thead>
        <tr>
          <th>Target</th><th>Stage</th><th>Backend / Mode</th>
          <th class="num">Avg In->Present</th><th class="num">Delta</th>
          <th class="num">Median</th><th class="num">10%-90%</th><th class="num">p99</th>
          <th class="num">Avg / 1% Low FPS</th><th class="num">Frame p99 (Hitches)</th>
          <th class="num">CPU / Peak RAM</th><th>PresentMode &amp; Queue</th>
        </tr>
      </thead>
      <tbody>{''.join(rows_html)}</tbody>
    </table>
    {diag_section}
    <h2>Methodology &amp; Notes</h2>
    <ul>{notes_li}</ul>
  </div>
</body>
</html>
"""
