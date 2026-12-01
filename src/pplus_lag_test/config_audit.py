"""Setup auditor for Brawl Online and regular Project+ Dolphin installations.

Inspects Dolphin.ini, GFX.ini, Brawl Online launcher Settings, and host display
refresh rates (on Windows via EnumDisplayDevicesW / EnumDisplaySettingsW) to
flag latency-adding misconfigurations before running a photodiode lag test.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# NTSC 59.94 Hz frame duration (1000 * 1001 / 60000 ms)
FRAME_MS = 1000.0 * 1001.0 / 60000.0

# Brawl Online [Online] InputDelay values (verified in GameplaySession.h):
#   0 = Normal Auto, -1 = Aggressive Auto, -2 = Smooth Auto, -3 = Fixed 0f,
#   1..9 = Fixed N frames.
DELAY_PROFILE_NORMAL = 0
DELAY_PROFILE_AGGRESSIVE = -1
DELAY_PROFILE_SMOOTH = -2
DELAY_FIXED_ZERO = -3

# Brawl Online GameplaySession.h delay profiles: list of (max_game_rtt_ms, delay_frames).
# Game RTT = control_rtt_ms + FRAME_MS (one frame cadence added in GameRoundTrip).
_NORMAL_THRESHOLDS = (
    (90.0, 1),
    (140.0, 2),
    (190.0, 3),
    (250.0, 4),
)
_AGGRESSIVE_THRESHOLDS = (
    (115.0, 1),
    (165.0, 2),
    (215.0, 3),
    (265.0, 4),
)
_SMOOTH_THRESHOLDS = (
    (45.0, 1),
    (95.0, 2),
    (145.0, 3),
    (195.0, 4),
)


def brawl_online_delay_label(setting: int) -> str:
    """Human-readable name for a Brawl Online ``[Online] InputDelay`` value."""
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


def brawl_online_delay_for_ping(setting: int, control_rtt_ms: float) -> int:
    """Compute Brawl Online GekkoNet local delay frames for a given ping RTT (ms).

    Matches ``ProfileInputDelay(level, GameRoundTrip(control_rtt_ms))`` in
    Brawl Online's ``GameplaySession.h``, where ``GameRoundTrip`` adds one
    frame (16.683 ms) to the measured control-socket round-trip time.
    """
    if setting == DELAY_FIXED_ZERO:
        return 0
    if 1 <= setting <= 9:
        return setting
    if control_rtt_ms < 0:
        return 1

    game_rtt = control_rtt_ms + FRAME_MS
    if setting == DELAY_PROFILE_AGGRESSIVE:
        table = _AGGRESSIVE_THRESHOLDS
    elif setting == DELAY_PROFILE_SMOOTH:
        table = _SMOOTH_THRESHOLDS
    else:
        table = _NORMAL_THRESHOLDS

    for limit_ms, delay_frames in table:
        if game_rtt < limit_ms:
            return delay_frames
    # Beyond the highest threshold, Brawl Online adds 1 frame per +50 ms (capped at 9)
    extra = int((game_rtt - table[-1][0]) // 50.0) + 1
    return min(9, table[-1][1] + extra)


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
        return float(raw.strip())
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
    refresh_hz: int
    max_refresh_hz: int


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
    """Detected Brawl Online or regular Project+ Dolphin installation."""

    kind: str  # "brawl_online" or "project_plus"
    dolphin_exe: Path | None
    launcher_dol: Path | None
    user_dir: Path | None
    brawl_iso: Path | None
    sd_raw: Path | None
    version: str = ""
    launcher_settings_path: Path | None = None


@dataclass
class AuditReport:
    """Complete setup audit for Dolphin, Brawl Online, and attached displays."""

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

    @property
    def primary_refresh_hz(self) -> int:
        for m in self.monitors:
            if m.is_primary and m.refresh_hz > 0:
                return m.refresh_hz
        for m in self.monitors:
            if m.refresh_hz > 0:
                return m.refresh_hz
        return 60

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_monitors() -> list[MonitorInfo]:
    """Enumerate active displays and their current/max refresh rates on Windows."""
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

        # Query friendly monitor string
        mon_dd = DISPLAY_DEVICEW()
        mon_dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        friendly = dd.DeviceString
        if user32.EnumDisplayDevicesW(dd.DeviceName, 0, ctypes.byref(mon_dd), 0) and mon_dd.DeviceString:
            friendly = mon_dd.DeviceString

        max_hz = int(cur.dmDisplayFrequency)
        mode_idx = 0
        while True:
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW)
            if not user32.EnumDisplaySettingsW(dd.DeviceName, mode_idx, ctypes.byref(dm), 0):
                break
            mode_idx += 1
            if dm.dmPelsWidth == cur.dmPelsWidth and dm.dmPelsHeight == cur.dmPelsHeight:
                if int(dm.dmDisplayFrequency) > max_hz:
                    max_hz = int(dm.dmDisplayFrequency)

        monitors.append(
            MonitorInfo(
                device_name=dd.DeviceName,
                friendly_name=friendly,
                is_primary=bool(dd.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE),
                width=int(cur.dmPelsWidth),
                height=int(cur.dmPelsHeight),
                refresh_hz=int(cur.dmDisplayFrequency),
                max_refresh_hz=max_hz,
            )
        )
    return monitors


def detect_brawl_online_install(appdata_dir: Path | None = None) -> DolphinInstall | None:
    """Auto-detect the standard Brawl Online installation on Windows/Linux."""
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


def audit_dolphin_setup(
    user_dir: Path,
    *,
    install_kind: str = "brawl_online",
    dolphin_version: str = "",
    launcher_settings_path: Path | None = None,
    monitors: list[MonitorInfo] | None = None,
) -> AuditReport:
    """Audit a Brawl Online or regular Project+ Dolphin user directory for display lag."""
    cfg_dir = user_dir / "Config"
    dolphin_ini = parse_ini(cfg_dir / "Dolphin.ini")
    gfx_ini = parse_ini(cfg_dir / "GFX.ini")

    gfx_backend = _ini_get(dolphin_ini, "Core", "GFXBackend", "D3D")
    audio_backend = _ini_get(dolphin_ini, "DSP", "Backend", "Cubeb")
    fullscreen = _ini_bool(dolphin_ini, "Display", "Fullscreen", False)
    render_to_main = _ini_bool(dolphin_ini, "Display", "RenderToMain", False)
    borderless = _ini_bool(gfx_ini, "Settings", "BorderlessFullscreen", False)
    vsync = _ini_bool(gfx_ini, "Hardware", "VSync", False)
    immediate_xfb = _ini_bool(gfx_ini, "Hacks", "ImmediateXFBEnable", True)
    early_xfb = _ini_bool(gfx_ini, "Hacks", "EarlyXFBOutput", True)
    cap_immediate_xfb = _ini_bool(gfx_ini, "Hacks", "CapImmediateXFB", False)
    rush_present = _ini_bool(dolphin_ini, "Core", "RushFramePresentation", True)
    smooth_early = _ini_bool(dolphin_ini, "Core", "SmoothEarlyPresentation", False)
    precision_timing = _ini_bool(dolphin_ini, "Core", "PrecisionFrameTiming", True)
    rollback_pacing = _ini_bool(dolphin_ini, "Core", "RollbackPresentPacing", True)
    sync_gpu = _ini_bool(dolphin_ini, "Core", "SyncGPU", False)
    emu_speed = _ini_float(dolphin_ini, "Core", "EmulationSpeed", 1.0)
    oc_enable = _ini_bool(dolphin_ini, "Core", "OverclockEnable", False)
    vi_oc_enable = _ini_bool(dolphin_ini, "Core", "VIOverclockEnable", False)
    session_backend = _ini_get(dolphin_ini, "Online", "SessionBackend", "gameplay")
    input_delay = _ini_int(dolphin_ini, "Online", "InputDelay", DELAY_PROFILE_NORMAL)

    # Check launcher Settings JSON if available (Brawl Online launcher syncs inputDelay)
    if launcher_settings_path and launcher_settings_path.is_file():
        try:
            raw = json.loads(launcher_settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                if not dolphin_version:
                    dolphin_version = str(raw.get("lastRunVersion") or "")
                if "InputDelay" not in dolphin_ini.get("Online", {}):
                    settings_obj = raw.get("settings")
                    s_delay = settings_obj.get("inputDelay") if isinstance(settings_obj, dict) else None
                    if isinstance(s_delay, int) and not isinstance(s_delay, bool):
                        input_delay = s_delay
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass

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
    if not fullscreen:
        add(
            "warn", "Display", "Dolphin.ini [Display] Fullscreen", "False", "True",
            "Windowed mode goes through the OS desktop compositor (DWM), adding latency.",
        )
    elif borderless:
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
    backend_norm = gfx_backend.strip().upper()
    if backend_norm in ("D3D", "D3D11", "D3D12", "VULKAN", "METAL"):
        add("pass", "Video", "Dolphin.ini [Core] GFXBackend", gfx_backend, "D3D11 / D3D12 / Vulkan",
            f"Low-latency graphics backend ({gfx_backend}) selected.")
    else:
        add(
            "warn", "Video", "Dolphin.ini [Core] GFXBackend", gfx_backend, "D3D11 / D3D12 / Vulkan",
            f"{gfx_backend} typically exhibits higher frame presentation latency than D3D11/D3D12/Vulkan.",
        )

    # 6. Modern Dolphin / Brawl Online frame presentation settings
    if install_kind == "brawl_online":
        if not rush_present:
            add(
                "warn", "Timing", "Dolphin.ini [Core] RushFramePresentation", "False", "True",
                "Enabling Rush Frame Presentation reduces frame pacing latency in Brawl Online.",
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

        delay_label = brawl_online_delay_label(input_delay)
        d_low = brawl_online_delay_for_ping(input_delay, 40.0)
        d_mid = brawl_online_delay_for_ping(input_delay, 90.0)
        add(
            "info", "Online", "Dolphin.ini [Online] InputDelay",
            f"{input_delay} ({delay_label})", "0 (Auto Normal) or Fixed 1 to 2f",
            f"Online local input delay is {d_low}f at 40 ms ping and {d_mid}f at 90 ms ping "
            f"(offline lag test runs at 0f added delay).",
        )
        if session_backend.lower() != "gameplay":
            add(
                "warn", "Online", "Dolphin.ini [Online] SessionBackend", session_backend, "gameplay",
                "SessionBackend is not 'gameplay'; whole-machine rollback uses heavier full-state snapshots.",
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
    for mon in monitors:
        tag = "Primary Display" if mon.is_primary else f"Display ({mon.device_name})"
        if mon.refresh_hz <= 0:
            add(
                "info",
                "Monitor",
                f"{tag}: {mon.friendly_name}",
                f"{mon.width}x{mon.height} (refresh rate reported as 0 Hz)",
                "Physical display with reported refresh rate",
                "Display driver reported 0 Hz (common on virtual/RDP displays); scanout breakdown will default to 60 Hz.",
            )
            continue
        actual = f"{mon.width}x{mon.height} @ {mon.refresh_hz} Hz (max {mon.max_refresh_hz} Hz)"
        if mon.max_refresh_hz > mon.refresh_hz:
            add(
                "fail" if mon.is_primary else "warn",
                "Monitor",
                f"{tag}: {mon.friendly_name}",
                actual,
                f"{mon.max_refresh_hz} Hz",
                f"Display is running at {mon.refresh_hz} Hz but supports {mon.max_refresh_hz} Hz! "
                f"Switching saves ~{(500.0 / mon.refresh_hz) - (500.0 / mon.max_refresh_hz):.1f} ms average scanout lag.",
            )
        elif mon.refresh_hz < 120:
            add(
                "info",
                "Monitor",
                f"{tag}: {mon.friendly_name}",
                actual,
                "120+ Hz",
                f"{mon.refresh_hz} Hz displays add ~{500.0 / mon.refresh_hz:.1f} ms average scanout latency "
                f"vs ~2.1 ms on a 240 Hz display.",
            )
        else:
            add(
                "pass",
                "Monitor",
                f"{tag}: {mon.friendly_name}",
                actual,
                f"{mon.max_refresh_hz} Hz",
                f"Running at maximum refresh rate ({mon.refresh_hz} Hz).",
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
        online_input_delay_label=brawl_online_delay_label(input_delay),
        monitors=monitors,
        findings=findings,
    )
