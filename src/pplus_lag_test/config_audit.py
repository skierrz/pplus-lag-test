"""Setup auditor for Brawl Online, Brawlback, EmissaryRecomp, and regular Project+ Dolphin.

Inspects Dolphin.ini, GFX.ini, Brawlback Client settings (allowlisted non-auth
fields only), EmissaryRecomp Config.toml, Brawl Online launcher Settings, and
host display refresh rates (on Windows via EnumDisplayDevicesW /
EnumDisplaySettingsW) to flag latency-adding misconfigurations before running a
photodiode lag test.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# NTSC 59.94 Hz frame duration (1000 * 1001 / 60000 ms)
FRAME_MS = 1000.0 * 1001.0 / 60000.0
ROUND_TRIP_FRAME_MS = 2.0 * FRAME_MS

# Brawl Online [Online] InputDelay values (verified in GameplaySession.h):
#   0 = Normal Auto, -1 = Aggressive Auto, -2 = Smooth Auto, -3 = Fixed 0f,
#   1..9 = Fixed N frames.
DELAY_PROFILE_NORMAL = 0
DELAY_PROFILE_AGGRESSIVE = -1
DELAY_PROFILE_SMOOTH = -2
DELAY_FIXED_ZERO = -3
# Offline Brawl/P+ pad thread reads 1 field before ipPad::update (~17.5 ms),
# matching Online 1f with Host Decode (~17.6-17.9 ms; launcher input_delay.ts).
OFFLINE_FEELS_LIKE_FRAMES = 1

BRAWLBACK_VIDEO_BACKENDS = ("D3D", "D3D12", "Vulkan", "OGL", "Metal")
_BRAWLBACK_BACKEND_CANONICAL = {
    "d3d": "D3D",
    "d3d11": "D3D",
    "d3d12": "D3D12",
    "vulkan": "Vulkan",
    "ogl": "OGL",
    "metal": "Metal",
}
BRAWLBACK_LATENCY_MODES = ("safe", "normal", "aggressive")

_BRAWLBACK_SETTINGS_STR_KEYS = (
    "brawlIsoPath",
    "projectPlusSdPath",
    "videoBackend",
    "latencyMode",
)
_BRAWLBACK_SETTINGS_BOOL_KEYS = (
    "startFullscreen",
    "latencyOverrideEnabled",
)
_BRAWLBACK_SETTINGS_INT_KEYS = (
    "aspectRatio",
    "internalResolution",
    "latencyOverrideDelay",
    "latencyOverrideRollback",
)


def normalize_brawlback_backend(raw: str | None) -> str | None:
    """Normalize a Brawlback ``videoBackend`` string to a canonical Dolphin backend name."""
    if not isinstance(raw, str):
        return None
    return _BRAWLBACK_BACKEND_CANONICAL.get(raw.strip().lower())

def _auto_input_delay(game_rtt_ms: float) -> int:
    """Exact port of ``AutoInputDelay(rtt_ms)`` in Brawl Online's ``GameplaySession.h``."""
    if game_rtt_ms < 90.0:
        return 1
    if game_rtt_ms < 140.0:
        return 2
    if game_rtt_ms < 190.0:
        return 3
    return 4


def _delay_for_depth(game_rtt_ms: float, depth: float) -> int:
    """Exact port of ``DelayForDepth(rtt_ms, depth)`` in Brawl Online's ``GameplaySession.h``."""
    x = (game_rtt_ms / ROUND_TRIP_FRAME_MS) - 0.5 - depth
    # C++ CeilFrames(x): smallest integer >= x; clamped to [1, 9].
    return max(1, min(9, int(math.ceil(x))))


def brawl_online_profile_delay_from_game_rtt(setting: int, game_rtt_ms: float) -> int:
    """Exact port of ``ProfileInputDelay(DelayLevel(setting), game_rtt_ms)`` from ``GameplaySession.h``."""
    if game_rtt_ms < 0.0:
        return 2  # DEFAULT_INPUT_DELAY
    aggressive = _delay_for_depth(game_rtt_ms, 3.0)
    normal = max(_auto_input_delay(game_rtt_ms), aggressive)
    if setting == DELAY_PROFILE_AGGRESSIVE:
        return min(aggressive, normal)
    if setting == DELAY_PROFILE_SMOOTH:
        return max(normal, min(9, min(normal + 1, _delay_for_depth(game_rtt_ms, 0.0))))
    return normal


def normalize_brawl_online_input_delay(value: Any) -> int:
    """Normalize a Brawl Online ``[Online] InputDelay`` value matching ``input_delay.ts``.

    Valid values are profiles (``0`` Normal, ``-1`` Aggressive, ``-2`` Smooth)
    and fixed frame counts (``-3`` = 0f, ``1..9`` = N frames). Booleans and
    out-of-range values fall back to ``DELAY_PROFILE_NORMAL`` (0).
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return DELAY_PROFILE_NORMAL
    if value in (
        DELAY_PROFILE_NORMAL,
        DELAY_PROFILE_AGGRESSIVE,
        DELAY_PROFILE_SMOOTH,
        DELAY_FIXED_ZERO,
    ) or (1 <= value <= 9):
        return value
    return DELAY_PROFILE_NORMAL


def brawl_online_delay_label(setting: int) -> str:
    """Human-readable name for a Brawl Online ``[Online] InputDelay`` value."""
    if isinstance(setting, bool):
        return "Auto (Normal)"
    if setting == DELAY_PROFILE_NORMAL:
        return "Auto (Normal)"
    if setting == DELAY_PROFILE_AGGRESSIVE:
        return "Auto (Aggressive)"
    if setting == DELAY_PROFILE_SMOOTH:
        return "Auto (Smooth)"
    if setting == DELAY_FIXED_ZERO:
        return "Fixed 0 frames"
    if 1 <= setting <= 9:
        return f"Fixed {setting} frame{'s' if setting != 1 else ''}"
    return f"Custom ({setting})"


def brawl_online_delay_for_ping(
    setting: int,
    control_rtt_ms: float,
    *,
    engine_profile_frames: int = 1,
) -> int:
    """Compute Brawl Online GekkoNet local delay frames for a given ping RTT (ms).

    Matches ``SettingInputDelay(control_rtt_ms)`` in Brawl Online's
    ``GameplaySession.cpp``:
      - Fixed settings (``-3`` = 0f, ``1..9`` = N frames) are returned verbatim.
      - Automatic profiles (``0`` Normal, ``-1`` Aggressive, ``-2`` Smooth) run
        ``ProfileInputDelay(level, GameRoundTrip(control_rtt_ms))`` (where
        ``GameRoundTrip`` adds 1 frame = 16.683 ms when ``control_rtt_ms >= 0``)
        plus ``engine_profile_frames`` (``Engine::ProfileDelayFrames()``, which
        is ``+1`` on Brawl Online Dolphin with Frame-End Present / ImmediateXFB
        and EmissaryRecomp for host-decoded controllers, and ``0`` for real Wii
        Remotes or when Frame-End Present is inactive), clamped to ``0..9``.
    """
    norm = normalize_brawl_online_input_delay(setting)
    if norm == DELAY_FIXED_ZERO:
        return 0
    if 1 <= norm <= 9:
        return norm
    game_rtt = -1.0 if control_rtt_ms < 0.0 else (control_rtt_ms + FRAME_MS)
    base = brawl_online_profile_delay_from_game_rtt(norm, game_rtt)
    eff_eng = max(0, min(9, int(engine_profile_frames)))
    return max(0, min(9, base + eff_eng))


def brawl_online_offline_delay_frames(
    input_delay: int,
    offline_enabled: bool,
    last_online_delay: int | None = None,
) -> int:
    """Exact port of ``offlineDelayFrames()`` from Brawl Online's ``launcher/src/common/input_delay.ts``.

    When ``offlineInputDelay`` ("Same delay offline") is enabled, Brawl Online
    delays offline controller reads by ``max(0, onlineFramesToMatch - 1)``
    frames because offline Brawl's pad thread already feels like 1f online
    with Host Decode.
    """
    if not offline_enabled:
        return 0
    norm = normalize_brawl_online_input_delay(input_delay)
    if norm == DELAY_FIXED_ZERO:
        online_frames = 0
    elif 1 <= norm <= 9:
        online_frames = norm
    elif (
        last_online_delay is not None
        and not isinstance(last_online_delay, bool)
        and isinstance(last_online_delay, int)
        and 0 <= last_online_delay <= 9
    ):
        online_frames = last_online_delay
    elif norm == DELAY_PROFILE_SMOOTH:
        online_frames = 2
    else:
        online_frames = 1
    return max(0, online_frames - OFFLINE_FEELS_LIKE_FRAMES)


def _semver_at_least(version: str, target: tuple[int, int, int]) -> bool | None:
    """Compare a ``vX.Y.Z`` version string against ``target``; returns None if unparseable."""
    if not version:
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    return (major, minor, patch) >= target


def brawlback_latency_label(
    latency_mode: str = "safe",
    *,
    override_enabled: bool = False,
    override_delay: int = 1,
    override_rollback: int = 5,
) -> str:
    """Human-readable summary of a Brawlback Client online latency setting."""
    if override_enabled:
        d_raw = 1 if isinstance(override_delay, bool) else int(override_delay)
        r_raw = 5 if isinstance(override_rollback, bool) else int(override_rollback)
        d_clamped = max(0, min(60, d_raw))
        r_clamped = max(1, min(10, r_raw))
        return f"Manual ({d_clamped}f delay / {r_clamped}f rollback)"
    norm = (latency_mode or "safe").strip().lower()
    if norm not in BRAWLBACK_LATENCY_MODES:
        norm = "safe"
    return f"Auto ({norm.capitalize()})"


def read_brawlback_client_settings(path: Path | None) -> dict[str, Any]:
    """Read ONLY allowlisted non-sensitive settings from ``brawlback-client.json``.

    Brawlback Client stores auth tokens and user profile metadata alongside
    ``settings`` in the same JSON file. This helper strictly reads only known
    graphics/path/latency keys inside ``settings`` and discards all other fields.
    """
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    settings = raw.get("settings")
    if not isinstance(settings, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _BRAWLBACK_SETTINGS_STR_KEYS:
        val = settings.get(key)
        if isinstance(val, str):
            out[key] = val
    for key in _BRAWLBACK_SETTINGS_BOOL_KEYS:
        val = settings.get(key)
        if isinstance(val, bool):
            out[key] = val
    for key in _BRAWLBACK_SETTINGS_INT_KEYS:
        val = settings.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    return out


def parse_ini(path: Path) -> dict[str, dict[str, str]]:
    """Parse a Dolphin INI file preserving case-exact section and key names."""
    data: dict[str, dict[str, str]] = {}
    if not path.is_file():
        return data
    section = ""
    for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        m = re.match(r"^\[(.+)\]$", line)
        if m:
            section = m.group(1).strip()
            data.setdefault(section, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            data.setdefault(section, {})[k.strip()] = v.strip()
    return data


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted trailing ``# ...`` comment from one TOML line."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            return line[:idx]
    return line


def _parse_toml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.match(r"^[+-]?0x[0-9a-fA-F_]+$", val):
        try:
            return int(val.replace("_", ""), 16)
        except ValueError:
            return val
    if re.match(r"^[+-]?\d[\d_]*$", val):
        try:
            return int(val.replace("_", ""))
        except ValueError:
            return val
    if re.match(r"^[+-]?\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d[\d_]*)?$", val):
        try:
            parsed = float(val.replace("_", ""))
            if math.isfinite(parsed):
                return parsed
        except ValueError:
            pass
    return val


def parse_toml(path: Path) -> dict[str, dict[str, Any]]:
    """Minimal stdlib-only TOML reader for EmissaryRecomp ``Config.toml``."""
    data: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return data
    section = ""
    for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        m = re.match(r"^\[([^\[\]]+)\]$", line)
        if m:
            section = m.group(1).strip()
            data.setdefault(section, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().strip('"').strip("'")
            data.setdefault(section, {})[key] = _parse_toml_scalar(v)
    return data


def _ini_get(ini: dict[str, dict[str, str]], section: str, key: str, default: str = "") -> str:
    return ini.get(section, {}).get(key, default)


def _ini_bool(ini: dict[str, dict[str, str]], section: str, key: str, default: bool) -> bool:
    raw = _ini_get(ini, section, key, "")
    if not raw:
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def _ini_int(ini: dict[str, dict[str, str]], section: str, key: str, default: int) -> int:
    raw = _ini_get(ini, section, key, "")
    if not raw:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _ini_float(ini: dict[str, dict[str, str]], section: str, key: str, default: float) -> float:
    raw = _ini_get(ini, section, key, "")
    if not raw:
        return default
    try:
        val = float(raw.strip())
        return val if math.isfinite(val) else default
    except ValueError:
        return default


@dataclass
class MonitorInfo:
    """Display mode and highest available refresh rate for one attached monitor."""

    device_name: str
    friendly_name: str
    is_primary: bool
    width: int
    height: int
    refresh_hz: float
    max_refresh_hz: float
    higher_hz_alt_modes: list[str] = field(default_factory=list)


@dataclass
class AuditFinding:
    """Single setup check result."""

    severity: str  # "pass", "info", "warn", "fail"
    category: str
    setting: str
    actual: str
    recommended: str
    message: str


@dataclass
class DolphinInstall:
    """Detected Brawl Online, Brawlback, EmissaryRecomp, or regular Project+ install."""

    kind: str  # "brawl_online", "brawlback", "emissary_recomp", or "project_plus"
    dolphin_exe: Path | None
    launcher_dol: Path | None
    user_dir: Path | None
    brawl_iso: Path | None
    sd_raw: Path | None
    version: str = ""
    launcher_settings_path: Path | None = None
    emissary_root: Path | None = None
    emissary_game_dir: Path | None = None
    online_user_dir: Path | None = None


@dataclass
class AuditReport:
    """Complete setup audit for Dolphin / Brawlback / EmissaryRecomp and attached displays."""

    install_kind: str
    dolphin_version: str
    user_dir: str
    gfx_backend: str
    audio_backend: str
    fullscreen: bool
    borderless_fullscreen: bool
    vsync: bool
    immediate_xfb: bool
    early_xfb: bool
    rush_frame_presentation: bool
    smooth_early_presentation: bool
    rollback_present_pacing: bool
    online_session_backend: str
    online_input_delay: int
    online_input_delay_label: str
    monitors: list[MonitorInfo] = field(default_factory=list)
    findings: list[AuditFinding] = field(default_factory=list)
    # Brawl Online 0.2.36+ offline input delay ("Same delay offline")
    online_offline_input_delay: int = 0
    online_offline_delay_enabled: bool = False
    # EmissaryRecomp-specific video telemetry (empty/zero on Dolphin)
    display_mode: str = ""
    vsync_mode: str = ""
    frame_interpolation_fps: int = 0
    frame_interpolation_mode: str = ""
    resolution_multiplier: float = 0.0
    msaa: int = 0
    anisotropy: int = 0
    # Brawlback-specific launch/rollback telemetry (empty/zero on other targets)
    brawlback_latency_mode: str = ""
    brawlback_override_enabled: bool = False
    brawlback_override_delay: int = 1
    brawlback_override_rollback: int = 5
    brawlback_internal_resolution: int = 0
    brawlback_gpu_determinism: str = ""

    @property
    def primary_refresh_hz(self) -> float:
        for m in self.monitors:
            if m.is_primary and m.refresh_hz > 0:
                return float(m.refresh_hz)
        for m in self.monitors:
            if m.refresh_hz > 0:
                return float(m.refresh_hz)
        return 60.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> AuditReport | None:
        """Rehydrate an ``AuditReport`` from a serialized JSON dict safely."""
        if not isinstance(raw, dict):
            return None
        install_kind = str(raw.get("install_kind") or "").strip()
        if not install_kind:
            return None

        def _s(key: str, default: str = "") -> str:
            v = raw.get(key)
            return str(v) if v is not None else default

        def _b(key: str, default: bool = False) -> bool:
            v = raw.get(key)
            return v if isinstance(v, bool) else default

        def _i(key: str, default: int = 0) -> int:
            v = raw.get(key)
            if isinstance(v, bool) or v is None:
                return default
            try:
                return int(v)
            except (TypeError, ValueError):
                return default

        def _f(key: str, default: float = 0.0) -> float:
            v = raw.get(key)
            if isinstance(v, bool) or v is None:
                return default
            try:
                fv = float(v)
                return fv if math.isfinite(fv) else default
            except (TypeError, ValueError):
                return default

        monitors: list[MonitorInfo] = []
        raw_mons = raw.get("monitors")
        if isinstance(raw_mons, list):
            for m in raw_mons:
                if not isinstance(m, dict):
                    continue
                try:
                    raw_rhz = m.get("refresh_hz", 0)
                    raw_mhz = m.get("max_refresh_hz", 0)
                    rhz = float(raw_rhz) if not isinstance(raw_rhz, bool) else 0.0
                    mhz = float(raw_mhz) if not isinstance(raw_mhz, bool) else 0.0
                    if not math.isfinite(rhz):
                        rhz = 0.0
                    if not math.isfinite(mhz):
                        mhz = 0.0
                    raw_alts = m.get("higher_hz_alt_modes")
                    alts = [str(x) for x in raw_alts] if isinstance(raw_alts, list) else []
                    monitors.append(
                        MonitorInfo(
                            device_name=str(m.get("device_name") or ""),
                            friendly_name=str(m.get("friendly_name") or ""),
                            is_primary=bool(m.get("is_primary", False)),
                            width=int(m.get("width", 0)) if not isinstance(m.get("width"), bool) else 0,
                            height=int(m.get("height", 0)) if not isinstance(m.get("height"), bool) else 0,
                            refresh_hz=rhz,
                            max_refresh_hz=mhz,
                            higher_hz_alt_modes=alts,
                        )
                    )
                except (TypeError, ValueError):
                    continue

        findings: list[AuditFinding] = []
        raw_findings = raw.get("findings")
        if isinstance(raw_findings, list):
            for f in raw_findings:
                if not isinstance(f, dict):
                    continue
                findings.append(
                    AuditFinding(
                        severity=str(f.get("severity") or "info"),
                        category=str(f.get("category") or ""),
                        setting=str(f.get("setting") or ""),
                        actual=str(f.get("actual") or ""),
                        recommended=str(f.get("recommended") or ""),
                        message=str(f.get("message") or ""),
                    )
                )

        return cls(
            install_kind=install_kind,
            dolphin_version=_s("dolphin_version"),
            user_dir=_s("user_dir"),
            gfx_backend=_s("gfx_backend"),
            audio_backend=_s("audio_backend"),
            fullscreen=_b("fullscreen"),
            borderless_fullscreen=_b("borderless_fullscreen"),
            vsync=_b("vsync"),
            immediate_xfb=_b("immediate_xfb", True),
            early_xfb=_b("early_xfb", True),
            rush_frame_presentation=_b("rush_frame_presentation"),
            smooth_early_presentation=_b("smooth_early_presentation"),
            rollback_present_pacing=_b("rollback_present_pacing"),
            online_session_backend=_s("online_session_backend"),
            online_input_delay=_i("online_input_delay", 0),
            online_input_delay_label=_s("online_input_delay_label"),
            monitors=monitors,
            findings=findings,
            online_offline_input_delay=max(0, min(9, _i("online_offline_input_delay", 0))),
            online_offline_delay_enabled=_b("online_offline_delay_enabled", False),
            display_mode=_s("display_mode"),
            vsync_mode=_s("vsync_mode"),
            frame_interpolation_fps=_i("frame_interpolation_fps", 0),
            frame_interpolation_mode=_s("frame_interpolation_mode"),
            resolution_multiplier=_f("resolution_multiplier", 0.0),
            msaa=_i("msaa", 0),
            anisotropy=_i("anisotropy", 0),
            brawlback_latency_mode=_s("brawlback_latency_mode"),
            brawlback_override_enabled=_b("brawlback_override_enabled"),
            brawlback_override_delay=_i("brawlback_override_delay", 1),
            brawlback_override_rollback=_i("brawlback_override_rollback", 5),
            brawlback_internal_resolution=_i("brawlback_internal_resolution", 0),
            brawlback_gpu_determinism=_s("brawlback_gpu_determinism"),
        )


def _query_ccd_display_map() -> dict[str, tuple[str, float]]:
    """Query Windows CCD (QueryDisplayConfig) for GDI device -> (EDID name, exact Hz).

    Returns exact fractional refresh rates (e.g. 59.940 Hz instead of Win32 DEVMODE's
    truncated integer 59) and true EDID monitor model names instead of 'Generic PnP Monitor'.
    """
    if os.name != "nt":
        return {}

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class DISPLAYCONFIG_RATIONAL(ctypes.Structure):
        _fields_ = [("Numerator", ctypes.c_uint32), ("Denominator", ctypes.c_uint32)]

    class DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
        _fields_ = [
            ("adapterId", LUID),
            ("id", ctypes.c_uint32),
            ("modeInfoIdx", ctypes.c_uint32),
            ("statusFlags", ctypes.c_uint32),
        ]

    class DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
        _fields_ = [
            ("adapterId", LUID),
            ("id", ctypes.c_uint32),
            ("modeInfoIdx", ctypes.c_uint32),
            ("outputTechnology", ctypes.c_uint32),
            ("rotation", ctypes.c_uint32),
            ("scaling", ctypes.c_uint32),
            ("refreshRate", DISPLAYCONFIG_RATIONAL),
            ("scanLineOrdering", ctypes.c_uint32),
            ("targetAvailable", ctypes.c_int32),
            ("statusFlags", ctypes.c_uint32),
        ]

    class DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
        _fields_ = [
            ("sourceInfo", DISPLAYCONFIG_PATH_SOURCE_INFO),
            ("targetInfo", DISPLAYCONFIG_PATH_TARGET_INFO),
            ("flags", ctypes.c_uint32),
        ]

    class DISPLAYCONFIG_MODE_INFO(ctypes.Structure):
        _fields_ = [("raw", ctypes.c_ubyte * 64)]

    class DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_uint32),
            ("size", ctypes.c_uint32),
            ("adapterId", LUID),
            ("id", ctypes.c_uint32),
        ]

    class DISPLAYCONFIG_SOURCE_DEVICE_NAME(ctypes.Structure):
        _fields_ = [
            ("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
            ("viewGdiDeviceName", ctypes.c_wchar * 32),
        ]

    class DISPLAYCONFIG_TARGET_DEVICE_NAME(ctypes.Structure):
        _fields_ = [
            ("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
            ("flags", ctypes.c_uint32),
            ("outputTechnology", ctypes.c_uint32),
            ("edidManufactureId", ctypes.c_uint16),
            ("edidProductCodeId", ctypes.c_uint16),
            ("connectorInstance", ctypes.c_uint32),
            ("monitorFriendlyDeviceName", ctypes.c_wchar * 64),
            ("monitorDevicePath", ctypes.c_wchar * 128),
        ]

    QDC_ONLY_ACTIVE_PATHS = 2
    DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME = 1
    DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME = 2
    user32 = ctypes.windll.user32

    try:
        num_paths = ctypes.c_uint32(0)
        num_modes = ctypes.c_uint32(0)
        rc = user32.GetDisplayConfigBufferSizes(
            QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), ctypes.byref(num_modes)
        )
        if rc != 0 or num_paths.value == 0:
            return {}
        paths = (DISPLAYCONFIG_PATH_INFO * num_paths.value)()
        modes = (DISPLAYCONFIG_MODE_INFO * max(num_modes.value, 1))()
        rc = user32.QueryDisplayConfig(
            QDC_ONLY_ACTIVE_PATHS,
            ctypes.byref(num_paths),
            paths,
            ctypes.byref(num_modes),
            modes,
            None,
        )
        if rc != 0:
            return {}
        result: dict[str, tuple[str, float]] = {}
        for i in range(num_paths.value):
            p = paths[i]
            src = DISPLAYCONFIG_SOURCE_DEVICE_NAME()
            src.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME
            src.header.size = ctypes.sizeof(DISPLAYCONFIG_SOURCE_DEVICE_NAME)
            src.header.adapterId = p.sourceInfo.adapterId
            src.header.id = p.sourceInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(src)) != 0:
                continue
            gdi_name = src.viewGdiDeviceName.strip()
            if not gdi_name:
                continue

            friendly = ""
            tgt = DISPLAYCONFIG_TARGET_DEVICE_NAME()
            tgt.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME
            tgt.header.size = ctypes.sizeof(DISPLAYCONFIG_TARGET_DEVICE_NAME)
            tgt.header.adapterId = p.targetInfo.adapterId
            tgt.header.id = p.targetInfo.id
            if user32.DisplayConfigGetDeviceInfo(ctypes.byref(tgt)) == 0:
                friendly = tgt.monitorFriendlyDeviceName.strip()

            num = p.targetInfo.refreshRate.Numerator
            den = p.targetInfo.refreshRate.Denominator
            exact_hz = round(float(num) / float(den), 3) if den > 0 and num > 0 else 0.0
            result[gdi_name] = (friendly, exact_hz)
        return result
    except Exception:
        return {}


def detect_monitors() -> list[MonitorInfo]:
    """Enumerate active displays and their exact fractional/max refresh rates on Windows."""
    if os.name != "nt":
        return []

    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("DeviceName", ctypes.c_wchar * 32),
            ("DeviceString", ctypes.c_wchar * 128),
            ("StateFlags", ctypes.c_ulong),
            ("DeviceID", ctypes.c_wchar * 128),
            ("DeviceKey", ctypes.c_wchar * 128),
        ]

    class DEVMODEW(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", ctypes.c_wchar * 32),
            ("dmSpecVersion", ctypes.c_ushort),
            ("dmDriverVersion", ctypes.c_ushort),
            ("dmSize", ctypes.c_ushort),
            ("dmDriverExtra", ctypes.c_ushort),
            ("dmFields", ctypes.c_ulong),
            ("dmPositionX", ctypes.c_long),
            ("dmPositionY", ctypes.c_long),
            ("dmDisplayOrientation", ctypes.c_ulong),
            ("dmDisplayFixedOutput", ctypes.c_ulong),
            ("dmColor", ctypes.c_short),
            ("dmDuplex", ctypes.c_short),
            ("dmYResolution", ctypes.c_short),
            ("dmTTOption", ctypes.c_short),
            ("dmCollate", ctypes.c_short),
            ("dmFormName", ctypes.c_wchar * 32),
            ("dmLogPixels", ctypes.c_ushort),
            ("dmBitsPerPel", ctypes.c_ulong),
            ("dmPelsWidth", ctypes.c_ulong),
            ("dmPelsHeight", ctypes.c_ulong),
            ("dmDisplayFlags", ctypes.c_ulong),
            ("dmDisplayFrequency", ctypes.c_ulong),
            ("dmICMMethod", ctypes.c_ulong),
            ("dmICMIntent", ctypes.c_ulong),
            ("dmMediaType", ctypes.c_ulong),
            ("dmDitherType", ctypes.c_ulong),
            ("dmReserved1", ctypes.c_ulong),
            ("dmReserved2", ctypes.c_ulong),
            ("dmPanningWidth", ctypes.c_ulong),
            ("dmPanningHeight", ctypes.c_ulong),
        ]

    ENUM_CURRENT_SETTINGS = -1
    DISPLAY_DEVICE_ACTIVE = 0x1
    DISPLAY_DEVICE_PRIMARY_DEVICE = 0x4
    user32 = ctypes.windll.user32
    ccd_map = _query_ccd_display_map()

    monitors: list[MonitorInfo] = []
    idx = 0
    while True:
        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if not user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dd), 0):
            break
        idx += 1
        if not (dd.StateFlags & DISPLAY_DEVICE_ACTIVE):
            continue

        cur = DEVMODEW()
        cur.dmSize = ctypes.sizeof(DEVMODEW)
        if not user32.EnumDisplaySettingsW(dd.DeviceName, ENUM_CURRENT_SETTINGS, ctypes.byref(cur)):
            continue

        # Prefer EDID friendly name + exact fractional refresh rate from CCD when available
        mon_dd = DISPLAY_DEVICEW()
        mon_dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        friendly = dd.DeviceString
        if user32.EnumDisplayDevicesW(dd.DeviceName, 0, ctypes.byref(mon_dd), 0) and mon_dd.DeviceString:
            friendly = mon_dd.DeviceString
        cur_hz: float = float(cur.dmDisplayFrequency)
        ccd_entry = ccd_map.get(dd.DeviceName)
        if ccd_entry is not None:
            ccd_name, ccd_hz = ccd_entry
            if ccd_name:
                friendly = ccd_name
            if ccd_hz > 1.0:
                cur_hz = ccd_hz

        max_hz: float = cur_hz
        best_hz_by_res: dict[tuple[int, int], int] = {}
        mode_idx = 0
        while True:
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW)
            if not user32.EnumDisplaySettingsW(dd.DeviceName, mode_idx, ctypes.byref(dm), 0):
                break
            mode_idx += 1
            res_key = (int(dm.dmPelsWidth), int(dm.dmPelsHeight))
            hz_val = int(dm.dmDisplayFrequency)
            if hz_val > best_hz_by_res.get(res_key, 0):
                best_hz_by_res[res_key] = hz_val
            if dm.dmPelsWidth == cur.dmPelsWidth and dm.dmPelsHeight == cur.dmPelsHeight:
                if float(hz_val) > max_hz + 0.5:
                    max_hz = float(hz_val)

        # Find lower resolutions that unlock a genuinely higher refresh rate (> max_hz + 1.5 Hz)
        higher_alt: list[str] = []
        cur_pixels = int(cur.dmPelsWidth) * int(cur.dmPelsHeight)
        higher_candidates = [
            (res, hz)
            for res, hz in best_hz_by_res.items()
            if hz > max_hz + 1.5 and (res[0] * res[1]) < cur_pixels
        ]
        higher_candidates.sort(key=lambda item: (-item[1], -(item[0][0] * item[0][1])))
        seen_hz: set[int] = set()
        for (rw, rh), hz in higher_candidates:
            if hz not in seen_hz:
                seen_hz.add(hz)
                higher_alt.append(f"{rw}x{rh} @ {hz} Hz")
            if len(higher_alt) >= 3:
                break

        monitors.append(
            MonitorInfo(
                device_name=dd.DeviceName,
                friendly_name=friendly,
                is_primary=bool(dd.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE),
                width=int(cur.dmPelsWidth),
                height=int(cur.dmPelsHeight),
                refresh_hz=cur_hz,
                max_refresh_hz=max_hz,
                higher_hz_alt_modes=higher_alt,
            )
        )
    monitors.sort(key=lambda m: (not m.is_primary, m.device_name))
    return monitors


_CONFLICTING_ADAPTER_PROCESSES: tuple[tuple[str, str], ...] = (
    ("dolphin", "Dolphin"),
    ("brawlback-dolphin", "Brawlback Dolphin"),
    ("wiicompiled", "EmissaryRecomp"),
    ("emissaryrecomp", "EmissaryRecomp"),
    ("losslessadaptermanager", "Lossless Adapter Manager"),
)


def detect_running_emulators() -> list[str]:
    """Return human-readable names of running emulators/tools that may hold the USB adapter."""
    if os.name != "nt":
        return []

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    my_pid = os.getpid()
    found: list[str] = []
    seen_lower: set[str] = set()
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(pe))
        while ok:
            if pe.th32ProcessID != my_pid:
                exe = pe.szExeFile.strip()
                exe_low = exe.lower()
                if "notificationdaemon" in exe_low:
                    ok = kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
                    continue
                if exe_low not in seen_lower:
                    for needle, label in _CONFLICTING_ADAPTER_PROCESSES:
                        if needle in exe_low:
                            seen_lower.add(exe_low)
                            found.append(f"{label} ({exe})")
                            break
            ok = kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(pe))
    except Exception:
        return []
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))
    return found


def _brawl_online_root_candidates(appdata_dir: Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    if appdata_dir is not None:
        candidates.append(appdata_dir)
    else:
        env_appdata = os.environ.get("APPDATA")
        if env_appdata:
            candidates.append(Path(env_appdata) / "Brawl Online")
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            candidates.append(Path(xdg) / "Brawl Online")
        candidates.append(Path.home() / ".config" / "Brawl Online")
    return candidates


def detect_brawl_online_install(appdata_dir: Path | None = None) -> DolphinInstall | None:
    """Auto-detect the standard Brawl Online installation on Windows/Linux."""
    candidates = _brawl_online_root_candidates(appdata_dir)

    for bo_root in candidates:
        netplay = bo_root / "netplay"
        if not netplay.is_dir():
            continue
        dolphin_exe = None
        for exe_name in ("Dolphin.exe", "BrawlOnline.exe", "dolphin-emu"):
            cand = netplay / exe_name
            if cand.is_file():
                dolphin_exe = cand
                break
        launcher_dol = None
        for launcher_dir in (netplay / "User" / "Launcher", netplay / "Launcher"):
            if not launcher_dir.is_dir():
                continue
            for dol_name in (
                "Project+ Offline Launcher.dol",
                "Project+ Launcher.dol",
                "Project+ Netplay Launcher.dol",
            ):
                cand = launcher_dir / dol_name
                if cand.is_file():
                    launcher_dol = cand
                    break
            if launcher_dol is not None:
                break
        user_dir = netplay / "User"
        if not user_dir.is_dir():
            user_dir = None

        settings_path = bo_root / "Settings"
        version = ""
        iso_path: Path | None = None
        if settings_path.is_file():
            try:
                raw = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict):
                    version = str(raw.get("lastRunVersion") or "")
                    settings_obj = raw.get("settings")
                    iso_str = settings_obj.get("isoPath", "") if isinstance(settings_obj, dict) else ""
                    if isinstance(iso_str, str) and iso_str:
                        p = Path(iso_str)
                        if p.is_file():
                            iso_path = p
            except (OSError, json.JSONDecodeError, TypeError, AttributeError):
                pass

        sd_raw = None
        if user_dir is not None:
            dolphin_ini = parse_ini(user_dir / "Config" / "Dolphin.ini")
            sd_str = _ini_get(dolphin_ini, "General", "WiiSDCardPath")
            if sd_str and Path(sd_str).is_file():
                sd_raw = Path(sd_str)
            elif (user_dir / "Wii" / "sd.raw").is_file():
                sd_raw = user_dir / "Wii" / "sd.raw"
            if iso_path is None:
                def_iso = _ini_get(dolphin_ini, "Core", "DefaultISO")
                if def_iso and Path(def_iso).is_file():
                    iso_path = Path(def_iso)
        if sd_raw is None and (netplay / "pponline-sd" / "sd.raw").is_file():
            sd_raw = netplay / "pponline-sd" / "sd.raw"

        return DolphinInstall(
            kind="brawl_online",
            dolphin_exe=dolphin_exe,
            launcher_dol=launcher_dol,
            user_dir=user_dir,
            brawl_iso=iso_path,
            sd_raw=sd_raw,
            version=version,
            launcher_settings_path=settings_path if settings_path.is_file() else None,
        )
    return None


def _version_sort_key(name: str) -> tuple[tuple[int, int | str], ...]:
    """Natural sort key for version folders so v0.10.0 sorts after v0.7.7."""
    parts = re.split(r"(\d+)", name)
    return tuple((1, int(p)) if p.isdigit() else (0, p.lower()) for p in parts if p)


def _resolve_dvd_root_path(raw: Any, *base_dirs: Path | None) -> Path | None:
    """Resolve an absolute or relative ``dvd_root`` path (disc image file or ``game/DATA`` dir)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw.strip())
    if p.is_absolute():
        return p if p.exists() else None
    for base in base_dirs:
        if base is not None:
            cand = base / p
            if cand.exists():
                return cand
    return p if p.exists() else None


def _read_emissary_game_json_iso(
    em_root: Path,
    *,
    require_image_flag: bool = False,
) -> Path | None:
    """Read EmissaryRecomp v0.7.10+ ``game.json`` direct disc image path if present.

    Brawl Online v0.7.7 also wrote ``game.json`` with ``"iso"`` (without ``"image": true``)
    to record the extraction source for ``game/DATA``. When ``require_image_flag`` is True,
    only return the ``.iso`` if ``"image": true`` is set.
    """
    gjson = em_root / "game.json"
    if not gjson.is_file():
        return None
    try:
        raw = json.loads(gjson.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(raw, dict):
            if require_image_flag and raw.get("image") is not True:
                return None
            iso_str = raw.get("iso")
            if isinstance(iso_str, str) and iso_str.strip():
                p = Path(iso_str.strip())
                if not p.is_absolute():
                    p = em_root / p
                if p.is_file():
                    return p
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return None


def _resolve_emissary_game_source(em_root: Path, user_dir: Path | None) -> Path | None:
    """Resolve an EmissaryRecomp Brawl disc image (.iso) or extracted ``game/DATA`` directory.

    Precedence:
      1. Explicit ``Config.toml`` ``[paths] dvd_root`` (file or directory)
      2. ``game.json`` with ``"image": true`` (v0.7.10+ direct disc image mode)
      3. Extracted ``game/DATA`` directory (v0.7.7 legacy installs, even if ``game.json`` also lists ``iso``)
      4. ``game.json`` ``"iso"`` fallback when ``game/DATA`` is absent
    """
    if user_dir is not None and (user_dir / "Config.toml").is_file():
        cfg = parse_toml(user_dir / "Config.toml")
        found = _resolve_dvd_root_path(cfg.get("paths", {}).get("dvd_root"), em_root, user_dir)
        if found is not None:
            return found
    iso_flagged = _read_emissary_game_json_iso(em_root, require_image_flag=True)
    if iso_flagged is not None:
        return iso_flagged
    if (em_root / "game" / "DATA").is_dir():
        return em_root / "game" / "DATA"
    return _read_emissary_game_json_iso(em_root, require_image_flag=False)


def detect_emissary_recomp_install(
    appdata_dir: Path | None = None,
    emissary_root: Path | None = None,
) -> DolphinInstall | None:
    """Auto-detect EmissaryRecomp inside Brawl Online (or a custom Emissary root)."""
    roots: list[tuple[Path, Path | None]] = []  # (emissary_root, brawl_online_root)
    if emissary_root is not None:
        inferred_bo = appdata_dir
        if inferred_bo is None and emissary_root.resolve().parent.name.lower() == "netplay":
            inferred_bo = emissary_root.resolve().parent.parent
        roots.append((emissary_root, inferred_bo))
    else:
        for bo_root in _brawl_online_root_candidates(appdata_dir):
            cand = bo_root / "netplay" / "emissary-recomp"
            if cand.is_dir():
                roots.append((cand, bo_root))

    for em_root, bo_root in roots:
        if not em_root.is_dir():
            continue
        version = ""
        program_name = "WiiCompiled.exe" if os.name == "nt" else "WiiCompiled"
        current_json = em_root / "current.json"
        if current_json.is_file():
            try:
                cur = json.loads(current_json.read_text(encoding="utf-8", errors="replace"))
                if isinstance(cur, dict):
                    version = str(cur.get("version") or "")
                    if isinstance(cur.get("program"), str) and cur["program"]:
                        program_name = cur["program"]
            except (OSError, json.JSONDecodeError, TypeError, AttributeError):
                pass

        exe_candidates: list[Path] = []
        if version:
            exe_candidates.append(em_root / "versions" / version / program_name)
        exe_candidates.extend(
            [
                em_root / "program" / program_name,
                em_root / program_name,
                em_root / "WiiCompiled.exe",
                em_root / "WiiCompiled",
            ]
        )
        versions_dir = em_root / "versions"
        if versions_dir.is_dir():
            for sub in sorted(versions_dir.iterdir(), key=lambda p: _version_sort_key(p.name), reverse=True):
                if sub.is_dir():
                    exe_candidates.append(sub / program_name)
                    exe_candidates.append(sub / "WiiCompiled.exe")
                    exe_candidates.append(sub / "WiiCompiled")

        exe_path: Path | None = None
        for cand in exe_candidates:
            if cand.is_file():
                exe_path = cand
                if not version and cand.parent.parent.name == "versions":
                    version = cand.parent.name
                break

        ud = em_root / "UserData"
        user_dir = ud if ud.is_dir() else None

        game_dir = _resolve_emissary_game_source(em_root, user_dir)

        sd_raw: Path | None = None
        if user_dir is not None and (user_dir / "sd.raw").is_file():
            sd_raw = user_dir / "sd.raw"

        online_user_dir: Path | None = None
        settings_path: Path | None = None
        if bo_root is not None:
            cand_online = bo_root / "netplay" / "User"
            if cand_online.is_dir():
                online_user_dir = cand_online
                if sd_raw is None:
                    d_ini = parse_ini(cand_online / "Config" / "Dolphin.ini")
                    sd_str = _ini_get(d_ini, "General", "WiiSDCardPath")
                    if sd_str and Path(sd_str).is_file():
                        sd_raw = Path(sd_str)
                    elif (cand_online / "Wii" / "sd.raw").is_file():
                        sd_raw = cand_online / "Wii" / "sd.raw"
            if sd_raw is None and (bo_root / "netplay" / "pponline-sd" / "sd.raw").is_file():
                sd_raw = bo_root / "netplay" / "pponline-sd" / "sd.raw"
            cand_settings = bo_root / "Settings"
            if cand_settings.is_file():
                settings_path = cand_settings

        return DolphinInstall(
            kind="emissary_recomp",
            dolphin_exe=exe_path,
            launcher_dol=None,
            user_dir=user_dir,
            brawl_iso=None,
            sd_raw=sd_raw,
            version=version,
            launcher_settings_path=settings_path,
            emissary_root=em_root,
            emissary_game_dir=game_dir,
            online_user_dir=online_user_dir,
        )
    return None


def _brawlback_install_root_candidates(install_dir: Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    if install_dir is not None:
        candidates.append(install_dir)
    else:
        env_local = os.environ.get("LOCALAPPDATA")
        if env_local:
            candidates.append(Path(env_local) / "Programs" / "Brawlback Client")
            candidates.append(Path(env_local) / "Brawlback Client")
        env_pf = os.environ.get("PROGRAMFILES")
        if env_pf:
            candidates.append(Path(env_pf) / "Brawlback Client")
        xdg_data = os.environ.get("XDG_DATA_HOME")
        if xdg_data:
            candidates.append(Path(xdg_data) / "Brawlback Client")
        candidates.append(Path.home() / "Brawlback Client")
        candidates.append(Path.home() / ".local" / "share" / "Brawlback Client")
        candidates.append(Path("/Applications") / "Brawlback Client")
        candidates.append(Path.home() / "Applications" / "Brawlback Client")
    return candidates


def _brawlback_client_settings_candidates(
    client_data_dir: Path | None = None,
    install_root: Path | None = None,
) -> list[Path]:
    candidates: list[Path] = []
    if client_data_dir is not None:
        candidates.append(client_data_dir / "brawlback-client.json")
        candidates.append(client_data_dir / "Client" / "brawlback-client.json")
        if install_root is not None:
            candidates.append(install_root / "Client" / "brawlback-client.json")
            candidates.append(install_root / "brawlback-client.json")
        return candidates
    if install_root is not None:
        candidates.append(install_root / "Client" / "brawlback-client.json")
        candidates.append(install_root / "brawlback-client.json")
    env_local = os.environ.get("LOCALAPPDATA")
    if env_local:
        candidates.append(Path(env_local) / "gg.brawlback.client" / "Client" / "brawlback-client.json")
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        candidates.append(Path(xdg_data) / "gg.brawlback.client" / "Client" / "brawlback-client.json")
    candidates.append(Path.home() / ".local" / "share" / "gg.brawlback.client" / "Client" / "brawlback-client.json")
    candidates.append(
        Path.home() / "Library" / "Application Support" / "gg.brawlback.client" / "Client" / "brawlback-client.json"
    )
    return candidates


def _read_brawlback_release_version(install_root: Path) -> str:
    rel_json = install_root / ".brawlback-release.json"
    if not rel_json.is_file():
        return ""
    try:
        raw = json.loads(rel_json.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(raw, dict):
            ver = raw.get("version")
            if isinstance(ver, str):
                return ver.strip()
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return ""


def _find_brawlback_user_dir(dolphin_dir: Path) -> Path | None:
    for name in ("User", "user"):
        cand = dolphin_dir / name
        if cand.is_dir():
            return cand
    return None


def _find_brawlback_exe(dolphin_dir: Path) -> Path | None:
    for rel in (
        Path("Dolphin.exe"),
        Path("Dolphin.AppImage"),
        Path("Dolphin.app") / "Contents" / "MacOS" / "Dolphin",
        Path("dolphin-emu"),
    ):
        cand = dolphin_dir / rel
        if cand.is_file():
            return cand
    return None


def _find_brawlback_launcher(dolphin_dir: Path, user_dir: Path | None) -> Path | None:
    search_dirs: list[Path] = []
    if user_dir is not None:
        search_dirs.append(user_dir / "Launcher")
    search_dirs.append(dolphin_dir / "Launcher")
    for ldir in search_dirs:
        if not ldir.is_dir():
            continue
        for dol_name in (
            "Project+ Offline Launcher.dol",
            "Project+ Netplay Launcher.dol",
            "Project+ Launcher.dol",
        ):
            cand = ldir / dol_name
            if cand.is_file():
                return cand
    return None


def _has_brawlback_marker(
    install_root: Path,
    dolphin_dir: Path,
    user_dir: Path | None,
) -> bool:
    return (
        (install_root / ".brawlback-release.json").is_file()
        or (install_root / "GameConfigs" / "project-plus" / "game.json").is_file()
        or (dolphin_dir / "brawlback-dolphin-nogui.exe").is_file()
        or (
            user_dir is not None
            and (user_dir / "Launcher" / "Project+ Netplay Launcher.dol").is_file()
        )
    )


def detect_brawlback_install(
    install_dir: Path | None = None,
    client_data_dir: Path | None = None,
) -> DolphinInstall | None:
    """Auto-detect the Brawlback Client installation and its bundled Dolphin."""
    for bb_root in _brawlback_install_root_candidates(install_dir):
        if not bb_root.is_dir():
            continue
        dolphin_dir: Path | None = None
        for sub in ("Dolphin", "dolphin"):
            if (bb_root / sub).is_dir():
                dolphin_dir = bb_root / sub
                break
        effective_root = bb_root
        if dolphin_dir is None:
            # Allow caller to point install_dir directly at the Dolphin folder
            if _find_brawlback_exe(bb_root) is not None or _find_brawlback_user_dir(bb_root) is not None:
                dolphin_dir = bb_root
                effective_root = bb_root.parent
            else:
                continue

        dolphin_exe = _find_brawlback_exe(dolphin_dir)
        user_dir = _find_brawlback_user_dir(dolphin_dir)
        launcher_dol = _find_brawlback_launcher(dolphin_dir, user_dir)
        if install_dir is None and not _has_brawlback_marker(effective_root, dolphin_dir, user_dir):
            continue
        if dolphin_exe is None and user_dir is None:
            continue

        version = _read_brawlback_release_version(effective_root)
        client_json: Path | None = None
        for cand in _brawlback_client_settings_candidates(client_data_dir, effective_root):
            if cand.is_file():
                client_json = cand
                break

        bb_settings = read_brawlback_client_settings(client_json)
        iso_path: Path | None = None
        raw_iso = bb_settings.get("brawlIsoPath", "")
        if isinstance(raw_iso, str) and raw_iso and Path(raw_iso).is_file():
            iso_path = Path(raw_iso)

        sd_raw: Path | None = None
        raw_sd = bb_settings.get("projectPlusSdPath", "")
        if isinstance(raw_sd, str) and raw_sd and Path(raw_sd).is_file():
            sd_raw = Path(raw_sd)

        if user_dir is not None:
            dolphin_ini = parse_ini(user_dir / "Config" / "Dolphin.ini")
            if sd_raw is None:
                sd_str = _ini_get(dolphin_ini, "General", "WiiSDCardPath")
                if sd_str and Path(sd_str).is_file():
                    sd_raw = Path(sd_str)
                elif (user_dir / "Wii" / "sd.raw").is_file():
                    sd_raw = user_dir / "Wii" / "sd.raw"
            if iso_path is None:
                def_iso = _ini_get(dolphin_ini, "Core", "DefaultISO")
                if def_iso and Path(def_iso).is_file():
                    iso_path = Path(def_iso)

        return DolphinInstall(
            kind="brawlback",
            dolphin_exe=dolphin_exe,
            launcher_dol=launcher_dol,
            user_dir=user_dir,
            brawl_iso=iso_path,
            sd_raw=sd_raw,
            version=version,
            launcher_settings_path=client_json,
        )
    return None


def resolve_brawlback_metadata(
    user_dir: Path | None,
) -> tuple[Path | None, str, Path | None]:
    """Resolve Brawlback Dolphin User dir, client version, and ``brawlback-client.json``.

    Only inherits the OS-default ``gg.brawlback.client`` settings file when
    ``user_dir`` is omitted, matches the auto-detected install, or sits inside a
    portable Brawlback Client root (recognized by Brawlback layout markers).
    """
    bb = detect_brawlback_install()
    if user_dir is None:
        if bb is None:
            return None, "", None
        return bb.user_dir, bb.version, bb.launcher_settings_path

    resolved_user = user_dir.resolve()
    if bb is not None and bb.user_dir is not None and bb.user_dir.resolve() == resolved_user:
        return user_dir, bb.version, bb.launcher_settings_path

    dolphin_dir = resolved_user.parent
    install_root = dolphin_dir.parent if dolphin_dir.name.lower() == "dolphin" else dolphin_dir
    version = _read_brawlback_release_version(install_root)
    settings_path: Path | None = None
    for cand in (
        install_root / "Client" / "brawlback-client.json",
        install_root / "brawlback-client.json",
    ):
        if cand.is_file():
            settings_path = cand
            break
    if settings_path is None and _has_brawlback_marker(install_root, dolphin_dir, resolved_user):
        for cand in _brawlback_client_settings_candidates(None, None):
            if cand.is_file():
                settings_path = cand
                break
    return user_dir, version, settings_path


def resolve_emissary_metadata(
    user_dir: Path | None,
    game_dir: Path | None = None,
    online_user_dir: Path | None = None,
) -> tuple[Path | None, str, Path | None, Path | None, Path | None]:
    """Resolve EmissaryRecomp UserData, version, game/DATA, online User dir, and Settings.

    Only inherits default AppData metadata when ``user_dir`` is omitted or matches
    the auto-detected AppData install; otherwise discovers portable sibling paths
    (``../current.json``, ``../game/DATA``, ``../../User``, ``../../../Settings``).
    """
    em = detect_emissary_recomp_install()
    if user_dir is None:
        if em is None:
            return None, "", game_dir, online_user_dir, None
        return (
            em.user_dir,
            em.version,
            game_dir or em.emissary_game_dir,
            online_user_dir or em.online_user_dir,
            em.launcher_settings_path,
        )

    resolved_user = user_dir.resolve()
    if em is not None and em.user_dir is not None and em.user_dir.resolve() == resolved_user:
        return (
            user_dir,
            em.version,
            game_dir or em.emissary_game_dir,
            online_user_dir or em.online_user_dir,
            em.launcher_settings_path,
        )

    em_root = resolved_user.parent
    version = ""
    current_json = em_root / "current.json"
    if current_json.is_file():
        try:
            cur = json.loads(current_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cur, dict):
                version = str(cur.get("version") or "")
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass

    resolved_game = game_dir or _resolve_emissary_game_source(em_root, user_dir)
    resolved_online = online_user_dir
    settings_path: Path | None = None
    if em_root.parent.name.lower() == "netplay":
        if resolved_online is None:
            cand_u = em_root.parent / "User"
            if cand_u.is_dir():
                resolved_online = cand_u
        cand_s = em_root.parent.parent / "Settings"
        if cand_s.is_file():
            settings_path = cand_s
    return user_dir, version, resolved_game, resolved_online, settings_path


def _audit_monitors(monitors: list[MonitorInfo], findings: list[AuditFinding]) -> None:
    """Append display refresh-rate checks for all attached monitors."""
    for mon in monitors:
        tag = "Primary Display" if mon.is_primary else f"Display ({mon.device_name})"
        if mon.refresh_hz <= 0:
            findings.append(
                AuditFinding(
                    "info",
                    "Monitor",
                    f"{tag}: {mon.friendly_name}",
                    f"{mon.width}x{mon.height} (refresh rate reported as 0 Hz)",
                    "Physical display with reported refresh rate",
                    "Display driver reported 0 Hz (common on virtual/RDP displays); scanout breakdown will default to 60 Hz.",
                )
            )
            continue
        hz_fmt = f"{mon.refresh_hz:.2f}".rstrip("0").rstrip(".")
        max_fmt = f"{mon.max_refresh_hz:.2f}".rstrip("0").rstrip(".")
        actual = f"{mon.width}x{mon.height} @ {hz_fmt} Hz (max {max_fmt} Hz)"
        if mon.max_refresh_hz > mon.refresh_hz + 0.5:
            findings.append(
                AuditFinding(
                    "fail" if mon.is_primary else "warn",
                    "Monitor",
                    f"{tag}: {mon.friendly_name}",
                    actual,
                    f"{max_fmt} Hz",
                    f"Display is running at {hz_fmt} Hz but supports {max_fmt} Hz! "
                    f"Switching saves ~{(500.0 / mon.refresh_hz) - (500.0 / mon.max_refresh_hz):.1f} ms average scanout lag.",
                )
            )
        elif mon.refresh_hz < 120.0:
            findings.append(
                AuditFinding(
                    "info",
                    "Monitor",
                    f"{tag}: {mon.friendly_name}",
                    actual,
                    "120+ Hz",
                    f"{hz_fmt} Hz displays add ~{500.0 / mon.refresh_hz:.1f} ms average scanout latency "
                    f"vs ~2.1 ms on a 240 Hz display.",
                )
            )
        else:
            findings.append(
                AuditFinding(
                    "pass",
                    "Monitor",
                    f"{tag}: {mon.friendly_name}",
                    actual,
                    f"{max_fmt} Hz",
                    f"Running at maximum refresh rate ({hz_fmt} Hz).",
                )
            )
        if mon.higher_hz_alt_modes:
            findings.append(
                AuditFinding(
                    "info",
                    "Monitor",
                    f"{tag} Higher-Hz Modes",
                    ", ".join(mon.higher_hz_alt_modes),
                    "Optional lower resolution for higher Hz",
                    f"{mon.friendly_name} supports higher refresh rates at lower resolutions: "
                    + ", ".join(mon.higher_hz_alt_modes)
                    + ".",
                )
            )


def _toml_int(section: dict[str, Any], key: str, default: int) -> int:
    raw = section.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        if isinstance(raw, float) and not math.isfinite(raw):
            return default
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return default


def _toml_float(section: dict[str, Any], key: str, default: float) -> float:
    raw = section.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _read_brawl_online_delay_config(
    online_user_dir: Path | None,
    dolphin_ini: dict[str, dict[str, str]] | None,
    launcher_settings_path: Path | None,
    known_version: str = "",
) -> tuple[int, int, bool, bool, str]:
    """Read Brawl Online ``InputDelay`` and ``OfflineInputDelay`` across INI, JSON, and Settings.

    Returns ``(input_delay, offline_input_delay, offline_delay_enabled, has_online_cfg, version)``.
    """
    ini = dolphin_ini
    if ini is None and online_user_dir is not None and (online_user_dir / "Config" / "Dolphin.ini").is_file():
        ini = parse_ini(online_user_dir / "Config" / "Dolphin.ini")
    online_sec = ini.get("Online", {}) if ini else {}

    input_delay = DELAY_PROFILE_NORMAL
    has_online_cfg = False
    if "InputDelay" in online_sec:
        input_delay = _ini_int(ini or {}, "Online", "InputDelay", DELAY_PROFILE_NORMAL)
        has_online_cfg = True

    offline_delay: int | None = None
    if "OfflineInputDelay" in online_sec:
        offline_delay = max(0, min(9, _ini_int(ini or {}, "Online", "OfflineInputDelay", 0)))
        has_online_cfg = True
    elif online_user_dir is not None:
        id_json = online_user_dir / "Online" / "input-delay.json"
        if id_json.is_file():
            try:
                raw_id = json.loads(id_json.read_text(encoding="utf-8-sig", errors="replace"))
                if isinstance(raw_id, dict):
                    od = raw_id.get("offlineDelay")
                    if isinstance(od, int) and not isinstance(od, bool):
                        offline_delay = max(0, min(9, od))
                        has_online_cfg = True
            except (OSError, json.JSONDecodeError, TypeError):
                pass

    version = known_version
    settings_loaded = False
    explicit_offline_on: bool | None = None
    last_online_delay: int | None = None
    if launcher_settings_path and launcher_settings_path.is_file():
        try:
            raw = json.loads(launcher_settings_path.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(raw, dict):
                settings_loaded = True
                if not version:
                    version = str(raw.get("lastRunVersion") or "")
                settings_obj = raw.get("settings")
                if isinstance(settings_obj, dict):
                    if "InputDelay" not in online_sec:
                        s_delay = settings_obj.get("inputDelay")
                        if isinstance(s_delay, int) and not isinstance(s_delay, bool):
                            input_delay = s_delay
                            has_online_cfg = True
                    s_off = settings_obj.get("offlineInputDelay")
                    if isinstance(s_off, bool):
                        explicit_offline_on = s_off
                    s_last = settings_obj.get("lastOnlineInputDelay")
                    if isinstance(s_last, int) and not isinstance(s_last, bool) and 0 <= s_last <= 9:
                        last_online_delay = s_last
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass

    if explicit_offline_on is not None:
        offline_enabled = explicit_offline_on
    elif offline_delay is not None and offline_delay > 0:
        offline_enabled = True
    elif settings_loaded and _semver_at_least(version, (0, 2, 36)) is True:
        # Brawl Online 0.2.36+ defaults settings.offlineInputDelay to true (omitted when default).
        offline_enabled = True
    else:
        offline_enabled = False

    if offline_delay is None:
        if settings_loaded and offline_enabled:
            offline_delay = brawl_online_offline_delay_frames(input_delay, True, last_online_delay)
            has_online_cfg = True
        else:
            offline_delay = 0

    return input_delay, offline_delay, offline_enabled, has_online_cfg, version


def audit_emissary_setup(
    user_dir: Path,
    *,
    emissary_version: str = "",
    emissary_game_dir: Path | None = None,
    online_user_dir: Path | None = None,
    launcher_settings_path: Path | None = None,
    monitors: list[MonitorInfo] | None = None,
) -> AuditReport:
    """Audit an EmissaryRecomp UserData folder (Config.toml) and attached displays."""
    cfg_path = user_dir / "Config.toml"
    cfg_exists = cfg_path.is_file()
    cfg = parse_toml(cfg_path) if cfg_exists else {}
    paths_sec = cfg.get("paths", {})
    video_sec = cfg.get("video", {})

    display_mode_raw = str(video_sec.get("display_mode", "borderless")).strip().lower()
    fullscreen = display_mode_raw in ("exclusive", "borderless", "fullscreen")
    borderless = display_mode_raw == "borderless"

    vsync_raw = video_sec.get("vsync", "auto")
    if isinstance(vsync_raw, bool):
        vsync_mode = "true" if vsync_raw else "false"
        vsync_on = vsync_raw
    else:
        vsync_mode = str(vsync_raw).strip().lower() or "auto"
        vsync_on = vsync_mode in ("true", "1", "on", "yes", "fifo")

    res_mult = _toml_float(video_sec, "resolution_multiplier", 1.0)
    msaa = _toml_int(video_sec, "msaa", 1)
    anisotropy = _toml_int(video_sec, "anisotropy", 1)
    interp_fps = _toml_int(video_sec, "frame_interpolation_fps", 60)
    interp_mode = str(video_sec.get("frame_interpolation_mode", "predict")).strip().lower()
    sharpening = _toml_int(video_sec, "sharpening", 0)
    brightness = _toml_int(video_sec, "brightness", 0)
    contrast = _toml_int(video_sec, "contrast", 0)
    vibrance = _toml_int(video_sec, "vibrance", 0)

    gfx_api_raw = str(video_sec.get("graphics_api", "auto")).strip()
    auto_api_file = user_dir / "automatic-graphics-api.txt"
    if gfx_api_raw.lower() in ("", "auto"):
        auto_hint = ""
        if auto_api_file.is_file():
            try:
                lines = auto_api_file.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                auto_hint = lines[0].strip() if lines else ""
            except OSError:
                auto_hint = ""
        gfx_backend = f"{auto_hint} (Auto)" if auto_hint else "Vulkan (Auto)"
    else:
        gfx_backend = gfx_api_raw

    # Read Brawl Online [Online] InputDelay & OfflineInputDelay if paired with Brawl Online netplay/User
    input_delay, offline_input_delay, offline_delay_enabled, has_online_cfg, _ = (
        _read_brawl_online_delay_config(online_user_dir, None, launcher_settings_path, "")
    )

    if monitors is None:
        monitors = detect_monitors()

    findings: list[AuditFinding] = []

    def add(sev: str, cat: str, setting: str, actual: str, rec: str, msg: str) -> None:
        findings.append(AuditFinding(sev, cat, setting, actual, rec, msg))

    if not cfg_exists:
        add(
            "warn", "Core", "Config.toml", "Missing", "Existing Config.toml",
            "Config.toml was not found in UserData; checks below reflect EmissaryRecomp defaults. "
            "Launch EmissaryRecomp once via Brawl Online to generate Config.toml.",
        )

    # 1. V-Sync
    if vsync_on:
        add(
            "fail", "Video", "Config.toml [video] vsync", vsync_mode, 'false or "auto"',
            "V-Sync is forced On. EmissaryRecomp uses Mailbox when available, or Fifo which adds "
            '1 to 2+ frames of display queue latency. Use false or "auto" for minimum lag.',
        )
    elif vsync_mode == "auto":
        add(
            "pass", "Video", "Config.toml [video] vsync", '"auto"', 'false or "auto"',
            'V-Sync "auto" defaults to off unless VRR reaches 96% of refresh.',
        )
    elif vsync_mode in ("false", "0", "off", "no"):
        add("pass", "Video", "Config.toml [video] vsync", vsync_mode, "false", "V-Sync is disabled.")
    elif vsync_mode == "mailbox":
        add(
            "info", "Video", "Config.toml [video] vsync", '"mailbox"', 'false or "auto"',
            "Mailbox present mode avoids tearing without Fifo queueing, though disabling V-Sync may save slight latency.",
        )
    else:
        add(
            "warn", "Video", "Config.toml [video] vsync", vsync_mode, 'false or "auto"',
            f"Unrecognized vsync value {vsync_mode!r}; verify V-Sync is disabled in EmissaryRecomp (F10 > Graphics).",
        )

    # 2. Display mode
    if display_mode_raw in ("exclusive", "fullscreen"):
        add(
            "pass", "Display", "Config.toml [video] display_mode", display_mode_raw, "exclusive",
            "Exclusive fullscreen is configured.",
        )
    elif display_mode_raw == "borderless":
        add(
            "pass", "Display", "Config.toml [video] display_mode", "borderless", "borderless or exclusive",
            "Borderless fullscreen is EmissaryRecomp's default and uses Windows flip-model "
            "Hardware: Independent Flip when V-Sync is off. Verify PresentMon reports Hardware: Independent Flip "
            "(or switch to exclusive if DWM composition occurs).",
        )
    else:
        add(
            "warn", "Display", "Config.toml [video] display_mode", display_mode_raw or "windowed", "exclusive",
            "Windowed mode goes through the OS desktop compositor (DWM), adding presentation latency.",
        )

    # 3. Frame interpolation / high-FPS presentation
    if interp_fps <= 0:
        add(
            "pass", "Timing", "Config.toml [video] frame_interpolation_fps", "Off (60 FPS)", "60 FPS (or Predict)",
            "Frame interpolation is off (native 60 FPS presentation, zero interpolation buffering).",
        )
    elif interp_fps <= 60:
        add(
            "pass", "Timing", "Config.toml [video] frame_interpolation_fps", f"{interp_fps} FPS", "60 FPS (or Predict)",
            "Native 60 FPS presentation with zero frame-interpolation buffering.",
        )
    elif interp_mode == "interpolate":
        add(
            "fail", "Timing", "Config.toml [video] frame_interpolation_mode",
            f'{interp_fps} FPS ("interpolate")', '60 FPS or "predict"',
            "Interpolate mode buffers an extra game frame (~16.7 ms latency) to blend intermediate "
            'frames. Switch to "predict" or 60 FPS for minimum input lag.',
        )
    elif interp_mode == "predict":
        add(
            "info", "Timing", "Config.toml [video] frame_interpolation_mode",
            f'{interp_fps} FPS ("predict")', '60 FPS or "predict"',
            f"Predict extrapolates intermediate frames to {interp_fps} FPS without full 1-frame "
            "interpolation buffering. Compare against 60 FPS with the photodiode to verify your display's response.",
        )
    else:
        add(
            "warn", "Timing", "Config.toml [video] frame_interpolation_mode",
            f'{interp_fps} FPS ("{interp_mode}")', '60 FPS or "predict"',
            "Unrecognized frame interpolation mode; verify latency against native 60 FPS.",
        )

    # 4. Graphics API
    gfx_norm = gfx_backend.strip().lower()
    if any(tok in gfx_norm for tok in ("vulkan", "d3d12", "direct3d", "metal", "auto")):
        add(
            "pass", "Video", "EmissaryRecomp Graphics API", gfx_backend, "Vulkan / Direct3D 12",
            f"Aurora SDL_GPU backend configured as {gfx_backend}.",
        )
    else:
        add(
            "warn", "Video", "EmissaryRecomp Graphics API", gfx_backend, "Vulkan / Direct3D 12",
            f"Unrecognized or non-standard graphics API ({gfx_backend}); Vulkan or Direct3D 12 is recommended.",
        )

    # 5. Resolution / MSAA / Anisotropy
    quality_str = f"{res_mult:g}x res, {msaa}x MSAA, {anisotropy}x aniso"
    if res_mult >= 4.0 or msaa >= 8:
        add(
            "warn", "Video", "Config.toml [video] Quality", quality_str, "<= 2.25x res, <= 4x MSAA",
            "Very high internal resolution or 8x MSAA increases GPU frame time and can cause pacing jitter.",
        )
    else:
        add(
            "pass", "Video", "Config.toml [video] Quality", quality_str, "<= 2.25x res, <= 4x MSAA",
            "GPU quality settings are within low-latency targets.",
        )

    # 6. Present picture post-processing
    if any(v != 0 for v in (sharpening, brightness, contrast, vibrance)):
        add(
            "info", "Video", "Config.toml [video] Picture Adjustments",
            f"sharp={sharpening}, bright={brightness}, contrast={contrast}, vibrance={vibrance}",
            "All 0 (neutral)",
            "Non-zero picture adjustments add a second present shader pass instead of a plain copy.",
        )

    # 7. Brawl disc image (.iso) or extracted game/DATA folder
    em_root_parent = user_dir.resolve().parent
    resolved_game_dir = (
        emissary_game_dir
        if (emissary_game_dir is not None and emissary_game_dir.exists())
        else _resolve_emissary_game_source(em_root_parent, user_dir)
    )
    if resolved_game_dir is not None:
        is_img = resolved_game_dir.is_file()
        add(
            "pass",
            "Core",
            "Config.toml [paths] dvd_root",
            "Found (disc image)" if is_img else "Found (game/DATA)",
            "Valid Brawl disc image or game/DATA",
            (
                "Brawl disc image is present and mounted read-only during tests (EmissaryRecomp direct disc image)."
                if is_img
                else "Extracted Brawl game/DATA directory is present (referenced read-only during tests)."
            ),
        )
    else:
        dvd_root_val = paths_sec.get("dvd_root", "")
        add(
            "fail",
            "Core",
            "Config.toml [paths] dvd_root",
            str(dvd_root_val or "(unset)"),
            "Valid Brawl disc image or game/DATA",
            "Brawl disc image (.iso) or extracted game/DATA folder was not found.",
        )

    # 8. Brawl Online delay & pacing context
    norm_delay = normalize_brawl_online_input_delay(input_delay)
    is_auto_delay = norm_delay in (DELAY_PROFILE_NORMAL, DELAY_PROFILE_AGGRESSIVE, DELAY_PROFILE_SMOOTH)
    delay_label = brawl_online_delay_label(input_delay)
    if has_online_cfg:
        d_low = brawl_online_delay_for_ping(norm_delay, 40.0, engine_profile_frames=1)
        d_mid = brawl_online_delay_for_ping(norm_delay, 90.0, engine_profile_frames=1)
        auto_note = (
            " (includes +1f Frame-End Present auto-profile adjustment; 1f online with GC Host Decode matches raw offline)"
            if is_auto_delay
            else " (fixed delay kept as set; 1f online with GC Host Decode matches raw offline)"
        )
        add(
            "info", "Online", "Brawl Online [Online] InputDelay",
            f"{input_delay} ({delay_label})", "0 (Auto Normal) or Fixed 1 to 2f",
            f"Online local input delay is {d_low}f at 40 ms ping and {d_mid}f at 90 ms ping{auto_note}.",
        )
        if offline_input_delay > 0:
            off_msg = (
                f"Brawl Online 'Same delay offline' adds +{offline_input_delay}f "
                f"(+{offline_input_delay * FRAME_MS:.2f} ms) during normal offline play so practice feels like online. "
                "The lag test forces OfflineInputDelay = 0 in its isolated temp config to measure raw baseline latency."
                if offline_delay_enabled
                else f"Dolphin.ini currently sets OfflineInputDelay = {offline_input_delay}f "
                f"(+{offline_input_delay * FRAME_MS:.2f} ms offline) while launcher 'Same delay offline' is off "
                "(re-synced on next Brawl Online launch). The lag test forces OfflineInputDelay = 0 in its isolated temp config."
            )
            add(
                "info",
                "Online",
                "Brawl Online [Online] OfflineInputDelay",
                f"{offline_input_delay}f (+{offline_input_delay * FRAME_MS:.2f} ms offline)",
                "0f for raw lag test (isolated automatically)",
                off_msg,
            )
        else:
            expected_off = brawl_online_offline_delay_frames(norm_delay, True) if offline_delay_enabled else 0
            off_msg = (
                f"Dolphin.ini currently has OfflineInputDelay = 0f (launcher 'Same delay offline' is enabled "
                f"and expects {expected_off}f on next launch; lag tests always force 0f in their isolated temp config)."
                if expected_off > 0
                else "No artificial offline input delay is active in Dolphin.ini."
            )
            add(
                "pass",
                "Online",
                "Brawl Online [Online] OfflineInputDelay",
                "0f",
                "0f for raw offline baseline",
                off_msg,
            )
    add(
        "info", "Online", "EmissaryRecomp Online Present Hold", "Adaptive (99th pct, 0 to 8 ms)",
        "Adaptive (online only)",
        "Online matches hold presentation adaptively (0 to 8 ms) to smooth rollback pacing; "
        "offline lag tests measure baseline unheld presentation.",
    )

    # 9. Monitors
    _audit_monitors(monitors, findings)

    return AuditReport(
        install_kind="emissary_recomp",
        dolphin_version=emissary_version,
        user_dir=str(user_dir),
        gfx_backend=gfx_backend,
        audio_backend="SDL3 Audio",
        fullscreen=fullscreen,
        borderless_fullscreen=borderless,
        vsync=vsync_on,
        immediate_xfb=True,
        early_xfb=True,
        rush_frame_presentation=True,
        smooth_early_presentation=False,
        rollback_present_pacing=True,
        online_session_backend="gameplay",
        online_input_delay=input_delay,
        online_input_delay_label=delay_label,
        monitors=monitors,
        findings=findings,
        online_offline_input_delay=offline_input_delay,
        online_offline_delay_enabled=offline_delay_enabled,
        display_mode=display_mode_raw or "borderless",
        vsync_mode=vsync_mode,
        frame_interpolation_fps=interp_fps,
        frame_interpolation_mode=interp_mode,
        resolution_multiplier=res_mult,
        msaa=msaa,
        anisotropy=anisotropy,
    )


def audit_dolphin_setup(
    user_dir: Path,
    *,
    install_kind: str = "brawl_online",
    dolphin_version: str = "",
    launcher_settings_path: Path | None = None,
    monitors: list[MonitorInfo] | None = None,
) -> AuditReport:
    """Audit a Brawl Online, Brawlback, or regular Project+ Dolphin user directory for display lag."""
    cfg_dir = user_dir / "Config"
    dolphin_ini = parse_ini(cfg_dir / "Dolphin.ini")
    gfx_ini = parse_ini(cfg_dir / "GFX.ini")

    is_brawlback = install_kind == "brawlback"
    is_brawl_online = install_kind == "brawl_online"
    default_backend = "Vulkan" if is_brawlback else "D3D"
    gfx_backend = _ini_get(dolphin_ini, "Core", "GFXBackend").strip() or default_backend
    audio_backend = _ini_get(dolphin_ini, "DSP", "Backend", "Cubeb").strip() or "Cubeb"
    fullscreen = _ini_bool(dolphin_ini, "Display", "Fullscreen", False)
    render_to_main = _ini_bool(dolphin_ini, "Display", "RenderToMain", False)
    vsync = _ini_bool(gfx_ini, "Hardware", "VSync", False)
    immediate_xfb = _ini_bool(gfx_ini, "Hacks", "ImmediateXFBEnable", True)
    early_xfb = _ini_bool(gfx_ini, "Hacks", "EarlyXFBOutput", True)
    cap_immediate_xfb = _ini_bool(gfx_ini, "Hacks", "CapImmediateXFB", False)
    rush_present = _ini_bool(dolphin_ini, "Core", "RushFramePresentation", True)
    smooth_early = _ini_bool(dolphin_ini, "Core", "SmoothEarlyPresentation", False)
    precision_timing = _ini_bool(dolphin_ini, "Core", "PrecisionFrameTiming", True)
    rollback_pacing = False if is_brawlback else _ini_bool(dolphin_ini, "Core", "RollbackPresentPacing", True)
    sync_gpu = _ini_bool(dolphin_ini, "Core", "SyncGPU", False)
    emu_speed = _ini_float(dolphin_ini, "Core", "EmulationSpeed", 1.0)
    oc_enable = _ini_bool(dolphin_ini, "Core", "OverclockEnable", False)
    vi_oc_enable = _ini_bool(dolphin_ini, "Core", "VIOverclockEnable", False)
    session_backend = "whole_machine" if is_brawlback else _ini_get(dolphin_ini, "Online", "SessionBackend", "gameplay")
    input_delay = 0 if is_brawlback else _ini_int(dolphin_ini, "Online", "InputDelay", DELAY_PROFILE_NORMAL)
    offline_input_delay = 0
    offline_delay_enabled = False

    # Brawlback-specific effective settings (overlay brawlback-client.json launch ticket values)
    bb_client_exists = bool(launcher_settings_path and launcher_settings_path.is_file())
    bb_client_loaded = False
    bb_gfx_from_client = False
    bb_invalid_backend: str | None = None
    bb_fs_from_client = False
    bb_invalid_res: int | None = None
    bb_latency_mode = "safe" if is_brawlback else ""
    bb_override_enabled = False
    bb_override_delay = 1
    bb_override_rollback = 5
    bb_internal_res = _ini_int(gfx_ini, "Settings", "InternalResolution", 1) if is_brawlback else 0
    bb_gpu_det = ""
    bb_mmu = False
    bb_cpu_thread = _ini_bool(dolphin_ini, "Core", "CPUThread", False)

    if is_brawlback:
        bb_settings = read_brawlback_client_settings(launcher_settings_path)
        if bb_settings:
            bb_client_loaded = True
            raw_vb = bb_settings.get("videoBackend", "")
            norm_vb = normalize_brawlback_backend(raw_vb)
            if norm_vb is not None:
                gfx_backend = norm_vb
                bb_gfx_from_client = True
            elif isinstance(raw_vb, str) and raw_vb.strip():
                bb_invalid_backend = raw_vb.strip()
                gfx_backend = bb_invalid_backend
                bb_gfx_from_client = True
            if "startFullscreen" in bb_settings:
                fullscreen = bool(bb_settings["startFullscreen"])
                bb_fs_from_client = True
            if "internalResolution" in bb_settings:
                ir = int(bb_settings["internalResolution"])
                if 1 <= ir <= 12:
                    bb_internal_res = ir
                else:
                    bb_invalid_res = ir
            lm = str(bb_settings.get("latencyMode", "safe")).strip().lower()
            if lm in BRAWLBACK_LATENCY_MODES:
                bb_latency_mode = lm
            if "latencyOverrideEnabled" in bb_settings:
                bb_override_enabled = bool(bb_settings["latencyOverrideEnabled"])
            if "latencyOverrideDelay" in bb_settings:
                bb_override_delay = max(0, min(60, int(bb_settings["latencyOverrideDelay"])))
            if "latencyOverrideRollback" in bb_settings:
                bb_override_rollback = max(1, min(10, int(bb_settings["latencyOverrideRollback"])))
            input_delay = bb_override_delay if bb_override_enabled else 0

        gs_dir = user_dir / "GameSettings"
        for gs_name in (
            "ID-Project+ Offline Launcher.ini",
            "ID-Project+ Netplay Launcher.ini",
            "ID-Project+ Launcher.ini",
        ):
            gs_path = gs_dir / gs_name
            if not gs_path.is_file():
                continue
            gs_ini = parse_ini(gs_path)
            core_sec = gs_ini.get("Core", {})
            if "MMU" in core_sec and not bb_gpu_det:
                bb_mmu = _ini_bool(gs_ini, "Core", "MMU", False)
            det = core_sec.get("GPUDeterminismMode", "").strip()
            if det:
                bb_gpu_det = det
                if "MMU" in core_sec:
                    bb_mmu = _ini_bool(gs_ini, "Core", "MMU", False)
                break
    elif is_brawl_online:
        input_delay, offline_input_delay, offline_delay_enabled, _, dolphin_version = (
            _read_brawl_online_delay_config(user_dir, dolphin_ini, launcher_settings_path, dolphin_version)
        )
    elif launcher_settings_path and launcher_settings_path.is_file():
        # Read launcher Settings JSON if provided for a custom Dolphin target
        input_delay, offline_input_delay, offline_delay_enabled, _, dolphin_version = (
            _read_brawl_online_delay_config(user_dir, dolphin_ini, launcher_settings_path, dolphin_version)
        )

    # Brawl Online 0.2.35+ changed GFX_BORDERLESS_FULLSCREEN default from False to True
    # (prevents D3D/Vulkan SetFullscreenState UI-thread close deadlocks; uses Windows flip-model Independent Flip).
    bo_ge_0235 = _semver_at_least(dolphin_version, (0, 2, 35)) if is_brawl_online else False
    default_borderless = bool(is_brawl_online and (bo_ge_0235 is True or bo_ge_0235 is None))
    borderless = _ini_bool(gfx_ini, "Settings", "BorderlessFullscreen", default_borderless)

    if monitors is None:
        monitors = detect_monitors()

    findings: list[AuditFinding] = []

    def add(sev: str, cat: str, setting: str, actual: str, rec: str, msg: str) -> None:
        findings.append(AuditFinding(sev, cat, setting, actual, rec, msg))

    # 1. VSync
    if vsync:
        add(
            "fail", "Video", "GFX.ini [Hardware] VSync", "True", "False",
            "VSync adds 1 to 2+ frames of display queue latency. Disable VSync for minimum lag.",
        )
    else:
        add("pass", "Video", "GFX.ini [Hardware] VSync", "False", "False", "VSync is disabled.")

    # 2. Immediate XFB
    if not immediate_xfb:
        add(
            "fail", "Video", "GFX.ini [Hacks] ImmediateXFBEnable", "False", "True",
            "Disabling Immediately Present XFB adds ~1 full frame (16.7 ms) of latency.",
        )
    else:
        add("pass", "Video", "GFX.ini [Hacks] ImmediateXFBEnable", "True", "True",
            "Immediately Present XFB is enabled.")

    # 3. Early XFB Output & CapImmediateXFB
    if not early_xfb:
        add(
            "warn", "Video", "GFX.ini [Hacks] EarlyXFBOutput", "False", "True",
            "Enabling Early XFB Output allows Dolphin to present frames sooner after copy.",
        )
    if cap_immediate_xfb:
        add(
            "warn", "Video", "GFX.ini [Hacks] CapImmediateXFB", "True", "False",
            "CapImmediateXFB can delay frame presentation; keep False unless tearing causes issues.",
        )

    # 4. Fullscreen & Borderless
    fs_setting_name = (
        "Brawlback Client startFullscreen" if bb_fs_from_client else "Dolphin.ini [Display] Fullscreen"
    )
    if not fullscreen:
        add(
            "warn", "Display", fs_setting_name, "False", "True",
            "Windowed mode goes through the OS desktop compositor (DWM), adding latency."
            + (" Enable 'Start in full screen' under Brawlback Settings > Graphics." if is_brawlback else ""),
        )
    elif borderless:
        if is_brawl_online:
            add(
                "pass", "Display", "Fullscreen Mode", "Borderless Fullscreen",
                "Borderless or Exclusive Fullscreen",
                "Borderless fullscreen is Brawl Online's default (0.2.35+, avoids D3D/Vulkan exclusive-fullscreen "
                "close deadlocks) and uses Windows flip-model Hardware: Independent Flip when VSync is off. "
                "Verify PresentMon reports Hardware: Independent Flip.",
            )
        elif is_brawlback:
            add(
                "info", "Display", "GFX.ini [Settings] BorderlessFullscreen", "True",
                "Exclusive or Borderless (Independent Flip)",
                "Borderless fullscreen uses Windows flip-model Hardware: Independent Flip on Windows 10/11 when "
                "VSync is off; switch to Exclusive Fullscreen if PresentMon reports Composed Flip.",
            )
        else:
            add(
                "warn", "Display", "GFX.ini [Settings] BorderlessFullscreen", "True", "False",
                "Exclusive fullscreen (BorderlessFullscreen = False) minimizes Windows DWM overhead "
                "compared to borderless fullscreen on older Windows/driver stacks.",
            )
    else:
        add("pass", "Display", "Fullscreen Mode", "Exclusive Fullscreen", "Exclusive Fullscreen",
            "Exclusive fullscreen is configured.")

    if render_to_main:
        add(
            "warn", "Display", "Dolphin.ini [Display] RenderToMain", "True", "False",
            "Render to Main Window prevents clean exclusive fullscreen presentation.",
        )

    # 5. Graphics backend
    gfx_setting_name = (
        "Brawlback Client videoBackend" if bb_gfx_from_client else "Dolphin.ini [Core] GFXBackend"
    )
    backend_norm = gfx_backend.strip().upper()
    if backend_norm in ("D3D", "D3D11", "D3D12", "VULKAN", "METAL"):
        add("pass", "Video", gfx_setting_name, gfx_backend, "D3D11 / D3D12 / Vulkan",
            f"Low-latency graphics backend ({gfx_backend}) selected.")
    else:
        add(
            "warn", "Video", gfx_setting_name, gfx_backend, "D3D11 / D3D12 / Vulkan",
            f"{gfx_backend} typically exhibits higher frame presentation latency than D3D11/D3D12/Vulkan.",
        )

    # 6. Modern Dolphin frame-presentation timing checks (shared by Brawl Online, Project+ Dolphin, and Brawlback)
    if not rush_present:
        add(
            "warn", "Timing", "Dolphin.ini [Core] RushFramePresentation", "False", "True",
            "Enabling Rush Frame Presentation allows Dolphin to fast-forward idle VI waits and cuts ~1 frame of lag.",
        )
    else:
        add("pass", "Timing", "Dolphin.ini [Core] RushFramePresentation", "True", "True",
            "Rush Frame Presentation is enabled.")

    if smooth_early:
        add(
            "fail", "Timing", "Dolphin.ini [Core] SmoothEarlyPresentation", "True", "False",
            "Smooth Early Presentation intentionally holds frames and increases total input lag.",
        )
    else:
        add("pass", "Timing", "Dolphin.ini [Core] SmoothEarlyPresentation", "False", "False",
            "Smooth Early Presentation is disabled.")

    if not precision_timing:
        add(
            "info", "Timing", "Dolphin.ini [Core] PrecisionFrameTiming", "False", "True",
            "Precision Frame Timing reduces host frame pacing jitter.",
        )

    if install_kind == "brawl_online":
        if rollback_pacing:
            add(
                "info", "Online", "Dolphin.ini [Core] RollbackPresentPacing", "True", "True (or False for min lag)",
                "Online matches hold presentation by 0 to 8 ms (adaptive) to smooth jitter. "
                "Does not apply during offline tests; set False if prioritizing minimum online latency.",
            )
        else:
            add(
                "pass", "Online", "Dolphin.ini [Core] RollbackPresentPacing", "False", "False",
                "Adaptive online present hold (0 to 8 ms) is disabled.",
            )

        norm_delay = normalize_brawl_online_input_delay(input_delay)
        is_auto_delay = norm_delay in (DELAY_PROFILE_NORMAL, DELAY_PROFILE_AGGRESSIVE, DELAY_PROFILE_SMOOTH)
        delay_label = brawl_online_delay_label(input_delay)
        bo_profile_frames = 1 if immediate_xfb else 0
        d_low = brawl_online_delay_for_ping(norm_delay, 40.0, engine_profile_frames=bo_profile_frames)
        d_mid = brawl_online_delay_for_ping(norm_delay, 90.0, engine_profile_frames=bo_profile_frames)
        auto_note = (
            " (includes +1f Frame-End Present auto-profile adjustment; 1f online with GC Host Decode matches raw offline)"
            if (bo_profile_frames > 0 and is_auto_delay)
            else " (fixed delay kept as set; 1f online with GC Host Decode matches raw offline)"
            if not is_auto_delay
            else " (Frame-End Present inactive because ImmediateXFBEnable=False)"
        )
        add(
            "info", "Online", "Dolphin.ini [Online] InputDelay",
            f"{input_delay} ({delay_label})", "0 (Auto Normal) or Fixed 1 to 2f",
            f"Online local input delay is {d_low}f at 40 ms ping and {d_mid}f at 90 ms ping{auto_note}.",
        )
        if offline_input_delay > 0:
            off_msg = (
                f"Brawl Online 'Same delay offline' adds +{offline_input_delay}f "
                f"(+{offline_input_delay * FRAME_MS:.2f} ms) during normal offline play so practice feels like online. "
                "The lag test forces OfflineInputDelay = 0 in its isolated temp config to measure raw baseline latency."
                if offline_delay_enabled
                else f"Dolphin.ini currently sets OfflineInputDelay = {offline_input_delay}f "
                f"(+{offline_input_delay * FRAME_MS:.2f} ms offline) while launcher 'Same delay offline' is off "
                "(re-synced on next Brawl Online launch). The lag test forces OfflineInputDelay = 0 in its isolated temp config."
            )
            add(
                "info",
                "Online",
                "Dolphin.ini [Online] OfflineInputDelay",
                f"{offline_input_delay}f (+{offline_input_delay * FRAME_MS:.2f} ms offline)",
                "0f for raw lag test (isolated automatically)",
                off_msg,
            )
        else:
            expected_off = brawl_online_offline_delay_frames(norm_delay, True) if offline_delay_enabled else 0
            off_msg = (
                f"Dolphin.ini currently has OfflineInputDelay = 0f (launcher 'Same delay offline' is enabled "
                f"and expects {expected_off}f on next launch; lag tests always force 0f in their isolated temp config)."
                if expected_off > 0
                else "No artificial offline input delay is active in Dolphin.ini."
            )
            add(
                "pass",
                "Online",
                "Dolphin.ini [Online] OfflineInputDelay",
                "0f",
                "0f for raw offline baseline",
                off_msg,
            )
        if session_backend.lower() != "gameplay":
            add(
                "warn", "Online", "Dolphin.ini [Online] SessionBackend", session_backend, "gameplay",
                "SessionBackend is not 'gameplay'; whole-machine rollback uses heavier full-state snapshots.",
            )
    elif is_brawlback:
        if not bb_client_loaded:
            if bb_client_exists:
                add(
                    "warn", "Core", "Brawlback Client Settings", "Empty or unreadable settings",
                    "Valid brawlback-client.json",
                    "brawlback-client.json exists but contained no recognized settings; checks reflect Dolphin INI defaults.",
                )
            else:
                add(
                    "info", "Core", "Brawlback Client Settings", "Not found (using Dolphin INI)", "brawlback-client.json",
                    "brawlback-client.json was not found; graphics and latency checks reflect Dolphin INI defaults only.",
                )
        if bb_invalid_res is not None:
            add(
                "warn", "Video", "Brawlback Internal Resolution", str(bb_invalid_res), "1x to 3x",
                f"brawlback-client.json specifies out-of-range internalResolution ({bb_invalid_res}); "
                "select 1x to 3x under Brawlback Settings > Graphics.",
            )
        elif bb_internal_res == 0:
            add(
                "info", "Video", "Brawlback Internal Resolution", "Auto (Window Size)", "1x to 3x",
                "Dolphin InternalResolution=0 (Auto Window Size) scales with output resolution and may "
                "render at 4x+ on 1440p/4K displays; use 1x to 3x fixed scale for consistent frame pacing.",
            )
        elif bb_internal_res < 0 or bb_internal_res > 12:
            add(
                "warn", "Video", "Brawlback Internal Resolution", str(bb_internal_res), "1x to 3x",
                f"Unrecognized InternalResolution ({bb_internal_res}); use 1x to 3x for low-latency rendering.",
            )
        elif bb_internal_res >= 4:
            add(
                "warn", "Video", "Brawlback Internal Resolution", f"{bb_internal_res}x", "1x to 3x",
                "4x+ internal resolution increases GPU frame time and can add frame-pacing jitter under "
                "single-core rollback emulation.",
            )
        else:
            add(
                "pass", "Video", "Brawlback Internal Resolution", f"{bb_internal_res}x", "1x to 3x",
                f"Internal resolution ({bb_internal_res}x) is within low-latency targets.",
            )

        gpu_det_disp = bb_gpu_det or "default"
        core_mode = "Dual-Core" if bb_cpu_thread else "Single-Core"
        if bb_mmu:
            add(
                "warn", "Core", "Brawlback Rollback Execution",
                f"{core_mode}, GPUDeterminism={gpu_det_disp}, MMU=True",
                "fake-completion, MMU=False",
                "MMU emulation is enabled in Project+ GameSettings, adding significant CPU overhead; "
                "Brawlback ships with MMU=False and GPUDeterminismMode=fake-completion.",
            )
        elif bb_gpu_det.lower() == "fake-completion":
            add(
                "pass", "Core", "Brawlback Rollback Execution",
                f"{core_mode}, GPUDeterminism={gpu_det_disp}, MMU=False",
                "fake-completion, MMU=False",
                "Brawlback Dolphin runs deterministic single-core execution (JIT64 SC) with "
                "fake-completion GPU determinism for GekkoNet whole-machine rollback (vi_begin_field).",
            )
        else:
            add(
                "info", "Core", "Brawlback Rollback Execution",
                f"{core_mode}, GPUDeterminism={gpu_det_disp}, MMU=False",
                "fake-completion, MMU=False",
                "Brawlback Project+ normally sets GPUDeterminismMode=fake-completion and MMU=False "
                "in User/GameSettings/ID-Project+ Offline Launcher.ini.",
            )

        bb_delay_label = brawlback_latency_label(
            bb_latency_mode,
            override_enabled=bb_override_enabled,
            override_delay=bb_override_delay,
            override_rollback=bb_override_rollback,
        )
        add(
            "info", "Online", "Brawlback Online Latency",
            bb_delay_label, "Auto (Safe) or Manual 1 to 2f",
            "Offline lag test runs at 0f added delay (matching Brawlback offline mode). Online "
            "matches use GekkoNet whole-machine rollback on vi_begin_field and add +16.683 ms per "
            "frame of input delay.",
        )

    # 7. Core emulation sanity checks
    if sync_gpu:
        add(
            "warn", "Core", "Dolphin.ini [Core] SyncGPU", "True", "False",
            "SyncGPU stalls the CPU on the GPU thread and can increase frame latency.",
        )
    if abs(emu_speed - 1.0) > 0.01:
        add(
            "fail", "Core", "Dolphin.ini [Core] EmulationSpeed", f"{emu_speed:g}", "1.0",
            "EmulationSpeed must be 1.0 (100%) for accurate real-time latency measurement.",
        )
    if oc_enable or vi_oc_enable:
        add(
            "warn", "Core", "Dolphin.ini [Core] CPU/VI Overclock",
            f"CPU={oc_enable}, VI={vi_oc_enable}", "False",
            "CPU or VI overclock changes emulated timing relative to Wii hardware.",
        )

    # 8. Audio backend
    if audio_backend.strip().lower() == "wasapi":
        add("pass", "Audio", "Dolphin.ini [DSP] Backend", audio_backend, "WASAPI",
            "Exclusive WASAPI audio backend selected.")
    else:
        add(
            "info", "Audio", "Dolphin.ini [DSP] Backend", audio_backend, "WASAPI (exclusive)",
            f"Using {audio_backend}; WASAPI offers lower audio buffer latency on Windows.",
        )

    # 9. Display refresh rate checks
    _audit_monitors(monitors, findings)

    final_delay_label = (
        brawlback_latency_label(
            bb_latency_mode,
            override_enabled=bb_override_enabled,
            override_delay=bb_override_delay,
            override_rollback=bb_override_rollback,
        )
        if is_brawlback
        else brawl_online_delay_label(input_delay)
    )

    return AuditReport(
        install_kind=install_kind,
        dolphin_version=dolphin_version,
        user_dir=str(user_dir),
        gfx_backend=gfx_backend,
        audio_backend=audio_backend,
        fullscreen=fullscreen,
        borderless_fullscreen=borderless,
        vsync=vsync,
        immediate_xfb=immediate_xfb,
        early_xfb=early_xfb,
        rush_frame_presentation=rush_present,
        smooth_early_presentation=smooth_early,
        rollback_present_pacing=rollback_pacing,
        online_session_backend=session_backend,
        online_input_delay=input_delay,
        online_input_delay_label=final_delay_label,
        monitors=monitors,
        findings=findings,
        online_offline_input_delay=offline_input_delay,
        online_offline_delay_enabled=offline_delay_enabled,
        brawlback_latency_mode=bb_latency_mode,
        brawlback_override_enabled=bb_override_enabled,
        brawlback_override_delay=bb_override_delay,
        brawlback_override_rollback=bb_override_rollback,
        brawlback_internal_resolution=bb_internal_res,
        brawlback_gpu_determinism=bb_gpu_det,
    )
