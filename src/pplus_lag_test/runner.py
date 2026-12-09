"""Isolated Dolphin / EmissaryRecomp session manager and end-to-end lag-test orchestrator.

Creates a lightweight temporary user/runtime directory that inherits the user's
real graphics/audio/shader configuration while pointing read-only at their
existing ``sd.raw`` and extracted disc files (never duplicating multi-GB assets)
and installing the Project+ 3.2.1 lag-test payload (via Dolphin ``[OnFrame]``
or EmissaryRecomp ``UserData/Codes/RSBE01.gct``).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .analysis import (
    BRAWL_NO_HOST_DECODE_ENGINE_FRAMES,
    BRAWL_OFFLINE_ENGINE_FRAMES,
    BRAWL_ONLINE_ENGINE_FRAMES,
    BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES,
    DEFAULT_CRT_REFERENCE_LABEL,
    FRAME_MS,
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    FullLagReport,
    _safe_bounded_int,
    analyze_run,
    build_brawl_online_projections,
    build_brawlback_projections,
    compute_breakdown,
    compute_diagnostics,
    compute_setup_grade,
    convert_waveforms_to_nits,
    render_html_report,
)
from .bench import (
    PresentMonRecorder,
    PresentTelemetrySummary,
    present_telemetry_diagnostics,
)
from .config_audit import (
    AuditReport,
    DolphinInstall,
    _find_brawlback_exe,
    _find_brawlback_launcher,
    _ini_get,
    _strip_toml_comment,
    audit_dolphin_setup,
    audit_emissary_setup,
    brawl_online_delay_for_ping,
    detect_brawl_online_install,
    detect_brawlback_install,
    detect_emissary_recomp_install,
    detect_running_emulators,
    normalize_brawlback_backend,
    parse_ini,
    read_brawlback_client_settings,
    resolve_brawlback_metadata,
    resolve_emissary_metadata,
)
from .payload import (
    DEFAULT_STAGE_PRESET,
    dolphin_dol_game_id,
    parse_gecko_codelist_limit,
    patch_gct_bytes,
    resolve_stage_preset,
    write_rsbe01_ini,
)
from .usb_protocol import (
    AdapterCapture,
    AdapterClient,
    LagTestRuntimeConfig,
    LibUsbAdapterClient,
    MockAdapterClient,
    ModeSwitchState,
    diagnose_empty_capture,
)


def _update_ini_file(path: Path, updates: dict[str, dict[str, str]]) -> None:
    """Update INI keys safely, stripping any duplicate occurrences across repeated sections."""
    lines = (
        path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        if path.is_file()
        else []
    )
    managed: dict[str, set[str]] = {sec: set(kv) for sec, kv in updates.items()}
    pending: dict[str, dict[str, str]] = {sec: dict(kv) for sec, kv in updates.items()}
    out: list[str] = []
    current: str | None = None

    def flush(sec: str | None) -> None:
        if sec is not None and sec in pending:
            for k, v in pending.pop(sec).items():
                out.append(f"{k} = {v}")

    for line in lines:
        m = re.match(r"^\s*\[(.+)\]\s*$", line)
        if m:
            flush(current)
            current = m.group(1).strip()
            out.append(f"[{current}]")
            continue
        m = re.match(r"^\s*([^=]+?)\s*=", line)
        if m and current in managed and m.group(1).strip() in managed[current]:
            key = m.group(1).strip()
            if current in pending and key in pending[current]:
                out.append(f"{key} = {pending[current].pop(key)}")
            # Any later duplicate occurrence of a managed key in the same or repeated
            # section is dropped so stale overrides (e.g. WiiSDCardAllowWrites = True)
            # can never take precedence over our safe values.
            continue
        out.append(line)

    flush(current)
    for sec, kv in pending.items():
        out.append(f"[{sec}]")
        for k, v in kv.items():
            out.append(f"{k} = {v}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def _copy_if_exists(
    src: Path,
    dst: Path,
    *,
    ignore_names: tuple[str, ...] = (),
    ignore_errors: bool = False,
) -> None:
    if not src.exists():
        return
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dst)
        except OSError:
            if not ignore_errors:
                raise
    elif src.is_dir():
        ignore = shutil.ignore_patterns(*ignore_names) if ignore_names else None
        if not ignore_errors:
            shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)
            return
        # Best-effort recursive copy for warm shader/pipeline caches that may hold
        # exclusive OS locks when another Dolphin instance is currently open.
        for root, dirs, files in os.walk(src):
            root_p = Path(root)
            rel = root_p.relative_to(src)
            if ignore is not None:
                ignored_set = ignore(str(root_p), list(dirs) + list(files))
                dirs[:] = [d for d in dirs if d not in ignored_set]
                files = [f for f in files if f not in ignored_set]
            dst_dir = dst / rel
            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            for fname in files:
                dst_file = dst_dir / fname
                try:
                    shutil.copy2(root_p / fname, dst_file)
                except OSError:
                    try:
                        dst_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue


VALID_DOLPHIN_BACKENDS = ("Vulkan", "D3D", "D3D12", "OGL")
VALID_EMISSARY_BACKENDS = ("vulkan", "d3d12", "auto")
VALID_DISPLAY_MODES = ("exclusive", "borderless", "windowed")
VALID_AUDIO_BACKENDS = ("WASAPI", "Cubeb", "No Audio Output")
VALID_EMISSARY_VSYNC = ("auto", "on", "off", "mailbox")
VALID_INTERP_MODES = ("predict", "interpolate")
VALID_ROLLBACK_MODES = ("offline", "active_rollback")

_COMMON_OVERRIDE_KEYS = frozenset({"gfx_backend", "display_mode", "vsync"})
_DOLPHIN_OVERRIDE_KEYS = frozenset(
    {"internal_resolution", "immediate_xfb", "early_xfb", "audio_backend"}
)
_BRAWL_ONLINE_ONLY_OVERRIDE_KEYS = frozenset(
    {"rush_frame_presentation", "smooth_early_presentation", "rollback_present_pacing"}
)
_EMISSARY_OVERRIDE_KEYS = frozenset(
    {
        "vsync_mode",
        "frame_interpolation_fps",
        "frame_interpolation_mode",
        "resolution_multiplier",
        "msaa",
    }
)
_ALL_OVERRIDE_KEYS = (
    _COMMON_OVERRIDE_KEYS
    | _DOLPHIN_OVERRIDE_KEYS
    | _BRAWL_ONLINE_ONLY_OVERRIDE_KEYS
    | _EMISSARY_OVERRIDE_KEYS
)


def _parse_opt_bool(raw: Any, field_name: str) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "on", "yes"):
        return True
    if s in ("false", "0", "off", "no"):
        return False
    raise ValueError(f"Invalid boolean override for {field_name}: {raw!r}")


def _parse_opt_int(raw: Any, field_name: str, lo: int, hi: int) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or isinstance(raw, float):
        raise ValueError(f"Invalid integer override for {field_name}: {raw!r}")
    if isinstance(raw, str):
        s = raw.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ValueError(f"Invalid integer override for {field_name}: {raw!r}")
        val = int(s)
    elif isinstance(raw, int):
        val = raw
    else:
        raise ValueError(f"Invalid integer override for {field_name}: {raw!r}")
    if not (lo <= val <= hi):
        raise ValueError(f"Override {field_name} must be between {lo} and {hi}, got {val}")
    return val


def _parse_opt_float(raw: Any, field_name: str, lo: float, hi: float) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Invalid numeric override for {field_name}: {raw!r}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric override for {field_name}: {raw!r}") from exc
    if not math.isfinite(val) or not (lo <= val <= hi):
        raise ValueError(f"Override {field_name} must be between {lo} and {hi}, got {val}")
    return val


@dataclass
class SettingOverrides:
    """Optional per-run isolated config overrides (never modifies real user configs)."""

    gfx_backend: str | None = None
    display_mode: str | None = None  # "exclusive" | "borderless" | "windowed"
    vsync: bool | None = None
    vsync_mode: str | None = None  # Emissary: "auto" | "on" | "off" | "mailbox"
    internal_resolution: int | None = None  # Dolphin: 0 (Auto) or 1..12
    immediate_xfb: bool | None = None
    early_xfb: bool | None = None
    rush_frame_presentation: bool | None = None
    smooth_early_presentation: bool | None = None
    rollback_present_pacing: bool | None = None
    audio_backend: str | None = None  # Dolphin: "WASAPI" | "Cubeb" | "No Audio Output"
    frame_interpolation_fps: int | None = None  # Emissary: 0, 60, 120, 144, 180, 240, 360
    frame_interpolation_mode: str | None = None  # Emissary: "predict" | "interpolate"
    resolution_multiplier: float | None = None  # Emissary: 0.5..4.0
    msaa: int | None = None  # Emissary: 1, 2, 4, 8

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None, *, install_kind: str = "") -> "SettingOverrides":
        if not raw:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("overrides must be a JSON object.")

        unknown = sorted(set(raw.keys()) - _ALL_OVERRIDE_KEYS)
        if unknown:
            raise ValueError(f"Unknown setting override key(s): {', '.join(unknown)}")

        # Reject cross-target override keys when values are actually provided.
        provided = {k for k, v in raw.items() if v is not None and v != ""}
        if install_kind == "emissary_recomp":
            bad = sorted(provided & (_DOLPHIN_OVERRIDE_KEYS | _BRAWL_ONLINE_ONLY_OVERRIDE_KEYS))
            if bad:
                raise ValueError(
                    f"Dolphin-only override(s) not supported on EmissaryRecomp: {', '.join(bad)}"
                )
        elif install_kind in ("brawl_online", "brawlback", "project_plus"):
            bad = sorted(provided & _EMISSARY_OVERRIDE_KEYS)
            if bad:
                raise ValueError(
                    f"EmissaryRecomp-only override(s) not supported on {install_kind}: {', '.join(bad)}"
                )
            if install_kind != "brawl_online":
                bad_bo = sorted(provided & _BRAWL_ONLINE_ONLY_OVERRIDE_KEYS)
                if bad_bo:
                    raise ValueError(
                        f"Brawl Online-only override(s) not supported on {install_kind}: {', '.join(bad_bo)}"
                    )

        gfx: str | None = None
        raw_gfx = str(raw.get("gfx_backend") or "").strip()
        if raw_gfx:
            if install_kind == "emissary_recomp":
                g_low = raw_gfx.lower()
                if g_low in ("d3d", "d3d11", "direct3d12", "dx12"):
                    g_low = "d3d12"
                if g_low not in VALID_EMISSARY_BACKENDS:
                    raise ValueError(
                        f"Invalid EmissaryRecomp gfx_backend {raw_gfx!r}; choose from {', '.join(VALID_EMISSARY_BACKENDS)}."
                    )
                gfx = g_low
            else:
                norm_map = {
                    "vulkan": "Vulkan",
                    "d3d": "D3D",
                    "d3d11": "D3D",
                    "d3d12": "D3D12",
                    "dx12": "D3D12",
                    "ogl": "OGL",
                    "opengl": "OGL",
                }
                gfx = norm_map.get(raw_gfx.lower())
                if gfx is None:
                    raise ValueError(
                        f"Invalid Dolphin gfx_backend {raw_gfx!r}; choose from Vulkan, D3D, D3D12, OGL."
                    )

        disp: str | None = None
        raw_disp = str(raw.get("display_mode") or "").strip().lower()
        if raw_disp:
            if raw_disp not in VALID_DISPLAY_MODES:
                raise ValueError(
                    f"Invalid display_mode {raw_disp!r}; choose from {', '.join(VALID_DISPLAY_MODES)}."
                )
            disp = raw_disp

        vsync_mode: str | None = None
        raw_vm = str(raw.get("vsync_mode") or "").strip().lower()
        if raw_vm:
            if raw_vm not in VALID_EMISSARY_VSYNC:
                raise ValueError(
                    f"Invalid vsync_mode {raw_vm!r}; choose from {', '.join(VALID_EMISSARY_VSYNC)}."
                )
            vsync_mode = raw_vm

        audio: str | None = None
        raw_audio = str(raw.get("audio_backend") or "").strip()
        if raw_audio:
            aud_map = {
                "wasapi": "WASAPI",
                "cubeb": "Cubeb",
                "none": "No Audio Output",
                "no audio output": "No Audio Output",
            }
            audio = aud_map.get(raw_audio.lower())
            if audio is None:
                raise ValueError(
                    f"Invalid audio_backend {raw_audio!r}; choose from WASAPI, Cubeb, No Audio Output."
                )

        interp_mode: str | None = None
        raw_im = str(raw.get("frame_interpolation_mode") or "").strip().lower()
        if raw_im:
            if raw_im not in VALID_INTERP_MODES:
                raise ValueError(
                    f"Invalid frame_interpolation_mode {raw_im!r}; choose from {', '.join(VALID_INTERP_MODES)}."
                )
            interp_mode = raw_im

        msaa = _parse_opt_int(raw.get("msaa"), "msaa", 1, 8)
        if msaa is not None and msaa not in (1, 2, 4, 8):
            raise ValueError(f"Override msaa must be 1, 2, 4, or 8, got {msaa}")

        return cls(
            gfx_backend=gfx,
            display_mode=disp,
            vsync=_parse_opt_bool(raw.get("vsync"), "vsync"),
            vsync_mode=vsync_mode,
            internal_resolution=_parse_opt_int(raw.get("internal_resolution"), "internal_resolution", 0, 12),
            immediate_xfb=_parse_opt_bool(raw.get("immediate_xfb"), "immediate_xfb"),
            early_xfb=_parse_opt_bool(raw.get("early_xfb"), "early_xfb"),
            rush_frame_presentation=_parse_opt_bool(
                raw.get("rush_frame_presentation"), "rush_frame_presentation"
            ),
            smooth_early_presentation=_parse_opt_bool(
                raw.get("smooth_early_presentation"), "smooth_early_presentation"
            ),
            rollback_present_pacing=_parse_opt_bool(
                raw.get("rollback_present_pacing"), "rollback_present_pacing"
            ),
            audio_backend=audio,
            frame_interpolation_fps=_parse_opt_int(
                raw.get("frame_interpolation_fps"), "frame_interpolation_fps", 0, 360
            ),
            frame_interpolation_mode=interp_mode,
            resolution_multiplier=_parse_opt_float(
                raw.get("resolution_multiplier"), "resolution_multiplier", 0.5, 4.0
            ),
            msaa=msaa,
        )

    def to_summary_dict(self, install_kind: str = "") -> dict[str, Any]:
        """Return only non-None overrides relevant to the target emulator."""
        out: dict[str, Any] = {}
        if self.gfx_backend is not None:
            out["gfx_backend"] = self.gfx_backend
        if self.display_mode is not None:
            out["display_mode"] = self.display_mode
        if install_kind == "emissary_recomp":
            if self.vsync_mode is not None:
                out["vsync"] = self.vsync_mode
            elif self.vsync is not None:
                out["vsync"] = "on" if self.vsync else "off"
            if self.frame_interpolation_fps is not None:
                out["frame_interpolation_fps"] = self.frame_interpolation_fps
            if self.frame_interpolation_mode is not None:
                out["frame_interpolation_mode"] = self.frame_interpolation_mode
            if self.resolution_multiplier is not None:
                out["resolution_multiplier"] = self.resolution_multiplier
            if self.msaa is not None:
                out["msaa"] = self.msaa
        else:
            if self.vsync is not None:
                out["vsync"] = self.vsync
            if self.internal_resolution is not None:
                out["internal_resolution"] = self.internal_resolution
            if self.immediate_xfb is not None:
                out["immediate_xfb"] = self.immediate_xfb
            if self.early_xfb is not None:
                out["early_xfb"] = self.early_xfb
            if install_kind == "brawl_online":
                if self.rush_frame_presentation is not None:
                    out["rush_frame_presentation"] = self.rush_frame_presentation
                if self.smooth_early_presentation is not None:
                    out["smooth_early_presentation"] = self.smooth_early_presentation
                if self.rollback_present_pacing is not None:
                    out["rollback_present_pacing"] = self.rollback_present_pacing
            if self.audio_backend is not None:
                out["audio_backend"] = self.audio_backend
        return out


class _LocalBrawlbackRendezvous:
    """Minimal loopback-only UDP rendezvous responder for Brawlback ``test_solo`` sessions."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self.registered_count: int = 0

    def start(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(0.25)
            port = int(sock.getsockname()[1])
            self._stop.clear()
            th = threading.Thread(
                target=self._loop,
                args=(sock,),
                name="pplus-bb-rendezvous",
                daemon=True,
            )
            th.start()
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self._sock = sock
        self.port = port
        self._thread = th
        return self.port

    def _loop(self, sock: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                # Windows UDP sockets raise WSAECONNRESET (10054) if a prior peer
                # closed its port; keep serving while the session is still active.
                if self._stop.is_set():
                    break
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8", errors="replace"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(msg, dict) and msg.get("type") == "register":
                self.registered_count += 1
                reply = {
                    "type": "manifest",
                    "match_id": str(msg.get("match_id") or ""),
                    "players": [
                        {
                            "player_id": str(msg.get("player_id") or "player-one"),
                            "seat": 1,
                            "endpoint": f"127.0.0.1:{addr[1]}",
                        }
                    ],
                }
                try:
                    sock.sendto(json.dumps(reply).encode("utf-8"), addr)
                except ConnectionResetError:
                    continue
                except OSError:
                    break

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=1.5)
        self._sock = None
        self._thread = None


def build_brawlback_active_rollback_ticket(
    *,
    rendezvous_port: int,
    brawl_iso: Path,
    sd_raw: Path,
    status_path: Path,
    delay_frames: int = 2,
    rollback_window: int = 5,
    stress_test: bool = False,
    video_backend: str = "Vulkan",
    internal_resolution: int = 2,
    aspect_ratio: int = 5,
    start_fullscreen: bool = True,
) -> dict[str, Any]:
    """Build a Brawlback ``managed-launch-v1`` ticket that activates real GekkoNet rollback hooks."""
    delay_clamped = _safe_bounded_int(delay_frames, 2, 0, 10)
    rb_clamped = _safe_bounded_int(rollback_window, 5, 1, 10)
    raw_ir = _safe_bounded_int(internal_resolution, 2, 0, 12)
    # Brawlback's managed-launch-v1 schema requires internal_resolution in 1..12 (0 is Auto in GFX.ini only).
    ir_clamped = raw_ir if raw_ir >= 1 else 2
    ar_clamped = _safe_bounded_int(aspect_ratio, 5, 0, 5)
    norm_vb = normalize_brawlback_backend(video_backend) or "Vulkan"
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ticket: dict[str, Any] = {
        "schema_version": 1,
        "mode": "netplay",
        "match_id": f"pplus-lag-test-solo-{int(time.time())}",
        "player_id": "player-one",
        "seat": 1,
        "players": [
            {
                "player_id": "player-one",
                "display_name": "P1",
                "seat": 1,
                "controller_type": "gamecube",
                "controller_tag": "",
                "controller_profile": "",
            }
        ],
        "rendezvous_addr": f"127.0.0.1:{int(rendezvous_port)}",
        "rendezvous_token": "local-pplus-lag-test",
        "expires_at": expires_at,
        "test_solo": True,
        "game": "project-plus",
        "input_delay_mode": "safe",
        "input_delay_override": delay_clamped,
        "rollback_window_override": rb_clamped,
        "enable_deep_logging": False,
        "enable_netplay_replays": False,
        "enable_random_inputs": False,
        "remote_ram_match": False,
        "aspect_ratio": ar_clamped,
        "video_backend": norm_vb,
        "internal_resolution": ir_clamped,
        "frame_boundary": 1,  # vi_begin_field (matches Brawlback online sessions)
        "gecko_codes_path": "",
        "wii_save_data_bin_path": "",
        "disable_project_plus_music": True,
        "brawl_iso_path": str(brawl_iso.resolve()),
        "project_plus_sd_path": str(sd_raw.resolve()),
        "sd_card_path": "",
        "game_path": "",
        "game_id": "RSBE01",
        "game_revision": 0,
        "game_platform": 2,
        "status_path": str(status_path.resolve()),
        "replay_output_path": "",
        "save_replays": False,
        "start_fullscreen": bool(start_fullscreen),
        "gamecube_memory_card_path": "",
        "wii_nand_path": "",
        "session_fingerprint": "0" * 64,
    }
    if stress_test:
        ticket["stress_test"] = True
        ticket["native_stress"] = True
        ticket["stress_interval"] = 1
    return ticket


def _alloc_distinct_loopback_ports(sock_type: int, count: int) -> list[int]:
    """Allocate ``count`` guaranteed-distinct loopback ephemeral ports."""
    sockets: list[socket.socket] = []
    try:
        ports: list[int] = []
        for _ in range(count):
            s = socket.socket(socket.AF_INET, sock_type)
            sockets.append(s)
            s.bind(("127.0.0.1", 0))
            ports.append(int(s.getsockname()[1]))
        return ports
    finally:
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass


def _brawl_online_harness_rpc(port: int, obj: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise OSError("Empty reply from Dolphin harness socket")
        line = buf.decode("utf-8", errors="replace").splitlines()[0]
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object reply from Dolphin harness")
        return parsed


def _set_toml_values(text: str, updates: dict[str, dict[str, str]]) -> str:
    """Update ``key = value`` entries inside TOML ``[section]`` blocks without losing other settings."""
    clean_text = text.lstrip("\ufeff")
    lines = clean_text.splitlines()
    for section, kv in updates.items():
        out: list[str] = []
        current = ""
        header_idx: int | None = None
        for ln in lines:
            stripped = _strip_toml_comment(ln).strip()
            m_sec = re.match(r"^\[([^\[\]]+)\]$", stripped)
            if m_sec:
                current = m_sec.group(1).strip()
                if current == section and header_idx is None:
                    header_idx = len(out)
                out.append(ln)
                continue
            if stripped.startswith("[[") and stripped.endswith("]]"):
                current = ""
                out.append(ln)
                continue
            if current == section and "=" in stripped:
                raw_key = stripped.split("=", 1)[0].strip()
                norm_key = raw_key.strip('"').strip("'")
                if norm_key in kv:
                    continue
            out.append(ln)
        if header_idx is None:
            if out and out[-1].strip():
                out.append("")
            header_idx = len(out)
            out.append(f"[{section}]")
        out[header_idx + 1 : header_idx + 1] = [f"{k} = {v}" for k, v in kv.items()]
        lines = out
    return "\n".join(lines).rstrip() + "\n"


def _hardlink_or_link(src: Path, dst: Path, *, allow_copy_max_bytes: int = 0) -> None:
    """Link ``src`` to ``dst`` with zero extra disk usage for large files.

    Prefers ``os.link`` (hard link). For small files (<= ``allow_copy_max_bytes``)
    falls back to ``shutil.copy2``. For large files (such as 2 GB ``sd.raw`` or
    ~200 MB engine DLLs), tries ``os.symlink`` before raising a clear error so
    multi-GB assets are never silently duplicated.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src, dst)
        return
    except OSError as link_err:
        size = src.stat().st_size
        if size <= allow_copy_max_bytes:
            shutil.copy2(src, dst)
            return
        try:
            os.symlink(src.resolve(), dst)
            return
        except OSError as sym_err:
            raise OSError(
                f"Cannot zero-copy link large file {src.name} ({size / (1024 * 1024):.0f} MiB) "
                f"into temporary runtime dir {dst.parent}: hard link failed ({link_err}) and "
                f"symlink failed ({sym_err}). Set TEMP/TMP on the same drive as EmissaryRecomp "
                "to avoid duplicating multi-GB files."
            ) from sym_err


# Explicit allowlist of per-game [Core] execution keys safe to preserve from
# source User/GameSettings/*.ini into the isolated runtime. Excludes all SD
# write, SI/adapter, graphics, speed, and third-party patch overrides so
# Dolphin's LocalGame INI layer can never defeat our isolation or safety guards.
_SAFE_GAMESETTINGS_CORE_KEYS = (
    "GPUDeterminismMode",
    "MMU",
    "CPUThread",
    "SyncOnSkipIdle",
    "FPRF",
    "AccurateNaNs",
    "FastDiscSpeed",
)


def _carry_safe_gamesettings(
    source_user_dir: Path | None,
    target_user_dir: Path,
    launcher_dol: Path,
) -> None:
    """Copy only allowlisted safe ``[Core]`` execution keys from matching GameSettings INIs."""
    if source_user_dir is None:
        return
    src_gs = source_user_dir / "GameSettings"
    if not src_gs.is_dir():
        return
    dst_gs = target_user_dir / "GameSettings"
    dst_gs.mkdir(parents=True, exist_ok=True)
    names = ["RSBE01.ini", "00000000.ini"]
    dol_ini = f"{dolphin_dol_game_id(launcher_dol)}.ini"
    if dol_ini not in names:
        names.append(dol_ini)
    for fname in names:
        src_path = src_gs / fname
        if not src_path.is_file():
            continue
        parsed = parse_ini(src_path)
        core_sec = parsed.get("Core", {})
        safe_core = {
            k: core_sec[k]
            for k in _SAFE_GAMESETTINGS_CORE_KEYS
            if k in core_sec and core_sec[k].strip()
        }
        if safe_core:
            _update_ini_file(dst_gs / fname, {"Core": safe_core})


def prepare_isolated_user_dir(
    source_user_dir: Path | None,
    target_user_dir: Path,
    *,
    launcher_dol: Path,
    brawl_iso: Path,
    sd_raw: Path,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    use_real_adapter: bool = True,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    gfx_backend: str | None = None,
    fullscreen: bool | None = None,
    internal_resolution: int | None = None,
    aspect_ratio: int | None = None,
    overrides: SettingOverrides | None = None,
    copy_launcher_dir: bool = False,
    copy_caches: bool = True,
    allow_brawl_online_keys: bool = True,
) -> Path:
    """Populate a temporary Dolphin User directory for a clean lag-test run.

    Copies user Config/Shaders/Cache/Wii (excluding ``sd.raw`` to avoid copying
    2 GB; tolerating locked cache files if another Dolphin instance is open),
    preserves only allowlisted safe ``[Core]`` GameSettings keys (such as
    Brawlback's ``GPUDeterminismMode`` and ``MMU`` without allowing LocalGame
    overrides of SD writes, adapters, or third-party patches), points
    ``WiiSDCardPath`` read-only at ``sd_raw``, optionally applies isolated
    per-run ``SettingOverrides``, configures GC adapter ports + rumble when
    ``use_real_adapter=True`` (or virtual pad when False), and installs the
    lag-test ``[OnFrame]`` GameSettings INI files.
    """
    target_user_dir.mkdir(parents=True, exist_ok=True)
    if source_user_dir is not None and source_user_dir.is_dir():
        _copy_if_exists(source_user_dir / "Config", target_user_dir / "Config")
        if copy_caches:
            _copy_if_exists(source_user_dir / "Cache", target_user_dir / "Cache", ignore_errors=True)
            _copy_if_exists(source_user_dir / "Shaders", target_user_dir / "Shaders", ignore_errors=True)
        # Copy Wii NAND metadata/SYSCONF but NEVER copy the 2 GB sd.raw image!
        # Tolerate locked NAND log files (e.g. play_rec.dat) if another Dolphin instance is open.
        _copy_if_exists(
            source_user_dir / "Wii",
            target_user_dir / "Wii",
            ignore_names=("sd.raw", "*.raw"),
            ignore_errors=True,
        )
        if copy_launcher_dir and (source_user_dir / "Launcher").is_dir():
            _copy_if_exists(source_user_dir / "Launcher", target_user_dir / "Launcher")
    if copy_launcher_dir and launcher_dol.is_file():
        dst_launcher = target_user_dir / "Launcher" / launcher_dol.name
        if not dst_launcher.is_file():
            dst_launcher.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(launcher_dol, dst_launcher)

    eff_gfx = (overrides.gfx_backend if (overrides and overrides.gfx_backend) else gfx_backend)
    eff_fs = fullscreen
    eff_borderless: bool | None = None
    clear_render_to_main = False
    if overrides and overrides.display_mode:
        clear_render_to_main = True
        if overrides.display_mode == "exclusive":
            eff_fs = True
            eff_borderless = False
        elif overrides.display_mode == "borderless":
            eff_fs = True
            eff_borderless = True
        elif overrides.display_mode == "windowed":
            eff_fs = False
            eff_borderless = False

    dolphin_updates: dict[str, dict[str, str]] = {
        "Analytics": {"Enabled": "False", "PermissionAsked": "True"},
        "AutoUpdate": {"CheckForUpdates": "False"},
        "Interface": {"ConfirmStop": "False", "OnScreenDisplayMessages": "False"},
        "Online": {"UPnP": "False", "OfflineInputDelay": "0"},
        "NetPlay": {"UseUPNP": "False"},
        "General": {
            "WiiSDCardPath": str(sd_raw.resolve()),
            "WiiSDCardSyncFolder": "",
        },
        "Core": {
            "DefaultISO": str(brawl_iso.resolve()),
            "WiiSDCard": "True",
            "WiiSDCardEnableFolderSync": "False",
            "WiiSDCardAllowWrites": "False",
            "EmulationSpeed": "1.0",
            "SlotA": "255",
            "Volume": "0",
        },
        "DSP": {
            "Volume": "0",
        },
    }
    if eff_gfx:
        dolphin_updates["Core"]["GFXBackend"] = eff_gfx
    if eff_fs is not None or clear_render_to_main:
        disp_sec: dict[str, str] = {}
        if eff_fs is not None:
            disp_sec["Fullscreen"] = "True" if eff_fs else "False"
        if clear_render_to_main:
            disp_sec["RenderToMain"] = "False"
        dolphin_updates["Display"] = disp_sec
    if overrides is not None:
        if overrides.rush_frame_presentation is not None:
            dolphin_updates["Core"]["RushFramePresentation"] = (
                "True" if overrides.rush_frame_presentation else "False"
            )
        if overrides.smooth_early_presentation is not None:
            dolphin_updates["Core"]["SmoothEarlyPresentation"] = (
                "True" if overrides.smooth_early_presentation else "False"
            )
        if allow_brawl_online_keys and overrides.rollback_present_pacing is not None:
            dolphin_updates["Core"]["RollbackPresentPacing"] = (
                "True" if overrides.rollback_present_pacing else "False"
            )
        if overrides.audio_backend is not None:
            dolphin_updates["DSP"]["Backend"] = overrides.audio_backend
    if use_real_adapter:
        dolphin_updates["Core"].update(
            {
                "SIDevice0": "12",
                "SIDevice1": "12",
                "SIDevice2": "12",
                "SIDevice3": "12",
                "AdapterRumble0": "True",
                "AdapterRumble1": "True",
                "AdapterRumble2": "True",
                "AdapterRumble3": "True",
            }
        )
    else:
        dolphin_updates["Core"].update(
            {
                "SIDevice0": "6",
                "SIDevice1": "0",
                "SIDevice2": "0",
                "SIDevice3": "0",
            }
        )
        dolphin_updates["SDL_Hints"] = {"SDL_JOYSTICK_HIDAPI_GAMECUBE": "0"}

    _update_ini_file(target_user_dir / "Config" / "Dolphin.ini", dolphin_updates)

    eff_ir = (
        overrides.internal_resolution
        if (overrides is not None and overrides.internal_resolution is not None)
        else internal_resolution
    )
    gfx_updates: dict[str, dict[str, str]] = {}
    gfx_settings_updates: dict[str, str] = {}
    if (
        isinstance(eff_ir, int)
        and not isinstance(eff_ir, bool)
        and 0 <= eff_ir <= 12
    ):
        gfx_settings_updates["InternalResolution"] = str(eff_ir)
    if (
        isinstance(aspect_ratio, int)
        and not isinstance(aspect_ratio, bool)
        and 0 <= aspect_ratio <= 5
    ):
        gfx_settings_updates["AspectRatio"] = str(aspect_ratio)
    if eff_borderless is not None:
        gfx_settings_updates["BorderlessFullscreen"] = "True" if eff_borderless else "False"
    if gfx_settings_updates:
        gfx_updates["Settings"] = gfx_settings_updates

    if overrides is not None:
        if overrides.vsync is not None:
            gfx_updates["Hardware"] = {"VSync": "True" if overrides.vsync else "False"}
        hacks_updates: dict[str, str] = {}
        if overrides.immediate_xfb is not None:
            hacks_updates["ImmediateXFBEnable"] = "True" if overrides.immediate_xfb else "False"
        if overrides.early_xfb is not None:
            hacks_updates["EarlyXFBOutput"] = "True" if overrides.early_xfb else "False"
        if hacks_updates:
            gfx_updates["Hacks"] = hacks_updates

    if gfx_updates:
        _update_ini_file(target_user_dir / "Config" / "GFX.ini", gfx_updates)

    _carry_safe_gamesettings(source_user_dir, target_user_dir, launcher_dol)
    write_rsbe01_ini(
        target_user_dir,
        launcher_path=launcher_dol,
        stage_preset=stage_preset,
        auto_boot=auto_boot,
        suppress_pause=suppress_pause,
    )
    return target_user_dir


def prepare_isolated_emissary_dir(
    emissary_exe: Path,
    source_user_dir: Path,
    target_root: Path,
    *,
    emissary_game_dir: Path,
    sd_raw: Path,
    stage_preset: str = DEFAULT_STAGE_PRESET,
    use_real_adapter: bool = True,
    auto_boot: bool = True,
    suppress_pause: bool = True,
    overrides: SettingOverrides | None = None,
) -> tuple[Path, Path, dict[str, str]]:
    """Populate a zero-copy isolated EmissaryRecomp runtime folder for a lag test.

    Hard-links the executable, DLLs/shared libs, and 2 GB ``sd.raw`` (never
    duplicating the 7+ GB extracted disc or 2 GB SD card), points ``Config.toml``
    ``dvd_root`` read-only at ``emissary_game_dir``, injects the lag-test Gecko
    codes into the temporary ``UserData/Codes/RSBE01.gct``, and enables volatile
    in-memory SD writes (``BRAWL_SD_VOLATILE_WRITES=1``).
    """
    src_prog_dir = emissary_exe.resolve().parent
    recomp_dir = target_root / "recomp"
    recomp_dir.mkdir(parents=True, exist_ok=True)
    online_core = target_root / "online_core"
    (online_core / "Config").mkdir(parents=True, exist_ok=True)

    # Hard-link binaries and shared libraries (zero disk bloat)
    small_fallback = 50 * 1024 * 1024  # <= 50 MiB small support files may copy if cross-device
    _hardlink_or_link(emissary_exe, recomp_dir / emissary_exe.name, allow_copy_max_bytes=small_fallback)
    for fname in ("dsp_coef.bin", "cacert.pem", "initial_pipeline_cache.db", "release.json"):
        src = src_prog_dir / fname
        if src.is_file():
            _hardlink_or_link(src, recomp_dir / fname, allow_copy_max_bytes=small_fallback)
    for pattern in ("*.dll", "*.so*"):
        for lib in src_prog_dir.glob(pattern):
            if lib.is_file():
                _hardlink_or_link(lib, recomp_dir / lib.name, allow_copy_max_bytes=small_fallback)
    for sub in ("Sys", "wii_bootstrap", "startup"):
        if (src_prog_dir / sub).is_dir():
            shutil.copytree(src_prog_dir / sub, recomp_dir / sub, dirs_exist_ok=True)

    # portable.txt pins EmissaryRecomp to <recomp_dir>/UserData exclusively
    (recomp_dir / "portable.txt").write_text(
        "Isolated pplus-lag-test runtime.\n", encoding="utf-8", newline="\n"
    )

    ud = recomp_dir / "UserData"
    (ud / "Codes").mkdir(parents=True, exist_ok=True)

    # Hard-link 2 GB sd.raw (opened read-only via BRAWL_SD_VOLATILE_WRITES=1)
    _hardlink_or_link(sd_raw, ud / "sd.raw", allow_copy_max_bytes=0)

    # Copy small NAND (dereferencing any junction so the user's real save is untouched,
    # while explicitly excluding sd.raw / *.raw so multi-GB SD cards are never duplicated)
    if (source_user_dir / "NAND").is_dir():
        shutil.copytree(
            source_user_dir / "NAND",
            ud / "NAND",
            symlinks=False,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("sd.raw", "*.raw"),
        )

    # Copy warm shader/pipeline caches (~1-2 MB) and auto graphics API preference (tolerate locks)
    src_cache = source_user_dir / "Cache"
    if src_cache.is_dir():
        (ud / "Cache").mkdir(parents=True, exist_ok=True)
        for cache_name in ("pipeline_cache.bin", "shader_cache_d3d12.bin"):
            cf = src_cache / cache_name
            if cf.is_file():
                try:
                    shutil.copy2(cf, ud / "Cache" / cache_name)
                except OSError:
                    pass
    auto_api_file = source_user_dir / "automatic-graphics-api.txt"
    if auto_api_file.is_file():
        try:
            shutil.copy2(auto_api_file, ud / "automatic-graphics-api.txt")
        except OSError:
            pass

    # Preserve the user's real Config.toml video/audio settings while pinning dvd_root read-only
    src_cfg = source_user_dir / "Config.toml"
    existing_cfg = src_cfg.read_text(encoding="utf-8-sig", errors="replace") if src_cfg.is_file() else ""
    dvd_posix = str(emissary_game_dir.resolve()).replace("\\", "/")
    toml_updates: dict[str, dict[str, str]] = {
        "paths": {"dvd_root": json.dumps(dvd_posix)},
    }
    if overrides is not None:
        vid_up: dict[str, str] = {}
        if overrides.gfx_backend is not None:
            vid_up["graphics_api"] = json.dumps(overrides.gfx_backend)
        if overrides.display_mode is not None:
            vid_up["display_mode"] = json.dumps(overrides.display_mode)
        if overrides.vsync_mode is not None:
            if overrides.vsync_mode == "on":
                vid_up["vsync"] = "true"
            elif overrides.vsync_mode == "off":
                vid_up["vsync"] = "false"
            else:
                vid_up["vsync"] = json.dumps(overrides.vsync_mode)
        elif overrides.vsync is not None:
            vid_up["vsync"] = "true" if overrides.vsync else "false"
        if overrides.frame_interpolation_fps is not None:
            vid_up["frame_interpolation_fps"] = str(int(overrides.frame_interpolation_fps))
        if overrides.frame_interpolation_mode is not None:
            vid_up["frame_interpolation_mode"] = json.dumps(overrides.frame_interpolation_mode)
        if overrides.resolution_multiplier is not None:
            vid_up["resolution_multiplier"] = str(float(overrides.resolution_multiplier))
        if overrides.msaa is not None:
            vid_up["msaa"] = str(int(overrides.msaa))
        if vid_up:
            toml_updates["video"] = vid_up
    updated_cfg = _set_toml_values(existing_cfg, toml_updates)
    (ud / "Config.toml").write_text(updated_cfg, encoding="utf-8", newline="\n")

    # Patch the isolated copy of UserData/Codes/RSBE01.gct with our lag-test Gecko codes
    src_gct = source_user_dir / "Codes" / "RSBE01.gct"
    if not src_gct.is_file():
        raise FileNotFoundError(
            f"Missing base Project+ GCT codeset at {src_gct}. Launch EmissaryRecomp once via "
            "Brawl Online (or place RSBE01.gct in UserData/Codes) first."
        )
    src_gc_txt = source_user_dir / "Codes" / "gc.txt"
    gc_txt_text = (
        src_gc_txt.read_text(encoding="utf-8-sig", errors="replace") if src_gc_txt.is_file() else ""
    )
    max_gct_bytes = parse_gecko_codelist_limit(gc_txt_text) if gc_txt_text else None
    patched_gct = patch_gct_bytes(
        src_gct.read_bytes(),
        stage_preset=stage_preset,
        auto_boot=auto_boot,
        suppress_pause=suppress_pause,
        max_gct_bytes=max_gct_bytes,
    )
    (ud / "Codes" / "RSBE01.gct").write_bytes(patched_gct)
    if gc_txt_text:
        (ud / "Codes" / "gc.txt").write_text(gc_txt_text, encoding="utf-8", newline="\n")

    # Minimal offline Brawl Online core config: GC adapter on all 4 ports, no Online/user.json,
    # and OfflineInputDelay = 0 so baseline measurements are never inflated by "Same delay offline".
    core_updates: dict[str, dict[str, str]] = {
        "Analytics": {"Enabled": "False", "PermissionAsked": "True"},
        "Online": {"UPnP": "False", "OfflineInputDelay": "0"},
        "Core": (
            {
                "SIDevice0": "12",
                "SIDevice1": "12",
                "SIDevice2": "12",
                "SIDevice3": "12",
                "AdapterRumble0": "True",
                "AdapterRumble1": "True",
                "AdapterRumble2": "True",
                "AdapterRumble3": "True",
            }
            if use_real_adapter
            else {
                "SIDevice0": "6",
                "SIDevice1": "6",
                "SIDevice2": "0",
                "SIDevice3": "0",
            }
        ),
    }
    _update_ini_file(online_core / "Config" / "Dolphin.ini", core_updates)

    env_overrides = {
        "BRAWL_SD_VOLATILE_WRITES": "1",
        "BRAWL_ONLINE_CORE": str(online_core.resolve()),
    }
    if not use_real_adapter:
        env_overrides["SDL_JOYSTICK_HIDAPI_GAMECUBE"] = "0"
        env_overrides["SDL_JOYSTICK_HIDAPI"] = "0"

    return recomp_dir / emissary_exe.name, recomp_dir, env_overrides


@dataclass
class RunOptions:
    """Configuration for executing one end-to-end Project+ lag-test run."""

    dolphin_exe: Path | None = None
    launcher_dol: Path | None = None
    user_dir: Path | None = None
    brawl_iso: Path | None = None
    sd_raw: Path | None = None
    emissary_game_dir: Path | None = None
    online_user_dir: Path | None = None
    install_kind: str = "brawl_online"  # "brawl_online", "brawlback", "emissary_recomp", or "project_plus"
    stage_preset: str = DEFAULT_STAGE_PRESET
    output_dir: Path = Path("lag-test-results")
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS
    crt_reference_label: str = DEFAULT_CRT_REFERENCE_LABEL
    await_button_press: bool = False
    use_variance_reduction: bool = True
    auto_boot: bool = True
    suppress_pause: bool = True
    auto_switch_mode: bool = True
    mock_adapter: bool = False
    skip_dolphin_launch: bool = False
    reclaim_timeout_s: float = 10.0
    enable_presentmon: bool = True
    presentmon_exe: Path | None = None
    overrides: SettingOverrides | None = None
    rollback_mode: str = "offline"  # "offline" | "active_rollback"
    rollback_delay_frames: int = 2
    rollback_window: int = 5
    rollback_stress: bool = False


def resolve_install(opts: RunOptions) -> DolphinInstall:
    """Merge explicit CLI/GUI overrides with auto-detected Brawl Online, Brawlback, or EmissaryRecomp install."""
    if opts.install_kind == "brawl_online":
        detected = detect_brawl_online_install()
        use_meta = (
            detected is not None
            and (
                opts.user_dir is None
                or detected.user_dir is None
                or opts.user_dir.resolve() == detected.user_dir.resolve()
            )
        )
        settings_path = detected.launcher_settings_path if use_meta else None
        if settings_path is None and opts.user_dir is not None:
            resolved_u = opts.user_dir.resolve()
            if resolved_u.parent.name.lower() == "netplay" and (resolved_u.parent.parent / "Settings").is_file():
                settings_path = resolved_u.parent.parent / "Settings"
        return DolphinInstall(
            kind=opts.install_kind,
            dolphin_exe=opts.dolphin_exe or (detected.dolphin_exe if detected else None),
            launcher_dol=opts.launcher_dol or (detected.launcher_dol if detected else None),
            user_dir=opts.user_dir or (detected.user_dir if detected else None),
            brawl_iso=opts.brawl_iso or (detected.brawl_iso if detected else None),
            sd_raw=opts.sd_raw or (detected.sd_raw if detected else None),
            version=detected.version if use_meta else "",
            launcher_settings_path=settings_path,
        )
    if opts.install_kind == "brawlback":
        detected = detect_brawlback_install()
        user_dir, bb_ver, settings_path = resolve_brawlback_metadata(opts.user_dir)
        same_as_detected = (
            detected is not None
            and (
                opts.user_dir is None
                or detected.user_dir is None
                or opts.user_dir.resolve() == detected.user_dir.resolve()
            )
        )
        dolphin_exe = opts.dolphin_exe or (detected.dolphin_exe if same_as_detected else None)
        launcher_dol = opts.launcher_dol or (detected.launcher_dol if same_as_detected else None)
        if not same_as_detected and user_dir is not None:
            dolphin_dir = user_dir.resolve().parent
            if dolphin_exe is None:
                dolphin_exe = _find_brawlback_exe(dolphin_dir)
            if launcher_dol is None:
                launcher_dol = _find_brawlback_launcher(dolphin_dir, user_dir)
        bb_settings = read_brawlback_client_settings(settings_path)
        iso_path = opts.brawl_iso
        if iso_path is None:
            raw_iso = bb_settings.get("brawlIsoPath", "")
            if isinstance(raw_iso, str) and raw_iso and Path(raw_iso).is_file():
                iso_path = Path(raw_iso)
            elif same_as_detected and detected is not None:
                iso_path = detected.brawl_iso
        sd_raw = opts.sd_raw
        if sd_raw is None:
            raw_sd = bb_settings.get("projectPlusSdPath", "")
            if isinstance(raw_sd, str) and raw_sd and Path(raw_sd).is_file():
                sd_raw = Path(raw_sd)
            elif same_as_detected and detected is not None:
                sd_raw = detected.sd_raw
        if user_dir is not None and (iso_path is None or sd_raw is None):
            d_ini = parse_ini(user_dir / "Config" / "Dolphin.ini")
            if sd_raw is None:
                sd_str = _ini_get(d_ini, "General", "WiiSDCardPath").strip()
                if sd_str and Path(sd_str).is_file():
                    sd_raw = Path(sd_str)
                elif (user_dir / "Wii" / "sd.raw").is_file():
                    sd_raw = user_dir / "Wii" / "sd.raw"
            if iso_path is None:
                def_iso = _ini_get(d_ini, "Core", "DefaultISO").strip()
                if def_iso and Path(def_iso).is_file():
                    iso_path = Path(def_iso)
        return DolphinInstall(
            kind="brawlback",
            dolphin_exe=dolphin_exe,
            launcher_dol=launcher_dol,
            user_dir=user_dir,
            brawl_iso=iso_path,
            sd_raw=sd_raw,
            version=bb_ver,
            launcher_settings_path=settings_path,
        )
    if opts.install_kind == "emissary_recomp":
        detected = detect_emissary_recomp_install()
        user_dir, em_ver, game_dir, online_ud, settings_path = resolve_emissary_metadata(
            opts.user_dir,
            opts.emissary_game_dir,
            opts.online_user_dir,
        )
        same_as_detected = (
            detected is not None
            and (
                opts.user_dir is None
                or detected.user_dir is None
                or opts.user_dir.resolve() == detected.user_dir.resolve()
            )
        )
        return DolphinInstall(
            kind="emissary_recomp",
            dolphin_exe=opts.dolphin_exe or (detected.dolphin_exe if same_as_detected else None),
            launcher_dol=None,
            user_dir=user_dir,
            brawl_iso=None,
            sd_raw=opts.sd_raw
            or (
                (user_dir / "sd.raw")
                if (user_dir is not None and (user_dir / "sd.raw").is_file())
                else (detected.sd_raw if same_as_detected else None)
            ),
            version=em_ver,
            launcher_settings_path=settings_path,
            emissary_root=(
                user_dir.resolve().parent
                if user_dir is not None
                else (detected.emissary_root if detected else None)
            ),
            emissary_game_dir=game_dir,
            online_user_dir=online_ud,
        )
    return DolphinInstall(
        kind=opts.install_kind,
        dolphin_exe=opts.dolphin_exe,
        launcher_dol=opts.launcher_dol,
        user_dir=opts.user_dir,
        brawl_iso=opts.brawl_iso,
        sd_raw=opts.sd_raw,
    )


def build_report_from_capture(
    capture: AdapterCapture,
    audit: AuditReport | None,
    *,
    target_emulator: str,
    install_kind: str | None = None,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    crt_reference_label: str = DEFAULT_CRT_REFERENCE_LABEL,
    include_online_projections: bool = True,
    stage_label: str = "selected stage",
    present_telemetry: PresentTelemetrySummary | None = None,
    overrides_applied: dict[str, Any] | None = None,
    rollback_session: dict[str, Any] | None = None,
    engine_pipeline_frames: int | None = None,
    extra_notes: list[str] | None = None,
) -> FullLagReport:
    """Analyze all runs in an AdapterCapture and assemble a FullLagReport."""
    analyses = [
        analyze_run(run_info, measures, added_delay_frames=0)
        for run_info, measures in zip(capture.runs, capture.measures_by_run)
    ]
    primary_idx = max(range(len(analyses)), key=lambda i: analyses[i].nb_measures, default=0)
    primary = analyses[primary_idx] if analyses else None

    eff_kind = install_kind or (audit.install_kind if audit is not None else "")
    is_brawlback_target = (
        eff_kind == "brawlback"
        if eff_kind
        else ("brawlback" in (target_emulator or "").lower())
    )

    is_active_rb = bool(
        isinstance(rollback_session, dict) and rollback_session.get("mode") == "active_rollback"
    )
    rb_effective = bool(
        is_active_rb
        and isinstance(rollback_session, dict)
        and (rollback_session.get("verified_running") is True or rollback_session.get("mock_preview") is True)
    )
    measured_rb_delay = (
        _safe_bounded_int(rollback_session.get("delay_frames"), 0, 0, 10)
        if (rb_effective and isinstance(rollback_session, dict))
        else 0
    )
    host_decode_active = bool(
        rb_effective and isinstance(rollback_session, dict) and rollback_session.get("host_decode_active")
    )

    if engine_pipeline_frames is not None:
        eff_engine_frames = max(0, min(10, int(engine_pipeline_frames)))
    elif eff_kind in ("brawl_online", "brawlback", "emissary_recomp", "project_plus"):
        if rb_effective and eff_kind == "brawl_online":
            # Brawl Online 0.2.35+ (0xFFE0 Frame-End Present):
            # - With Host Decode (GC / emulated Wii pad): HostDecodeReadAt reads right after
            #   PaceLoopTop() -> 0 extra engine frames (measured = base_0f + D * FRAME_MS).
            # - Without Host Decode (real Wii Remote): falls back to gfPadReadThread -> 1 engine frame.
            eff_engine_frames = (
                BRAWL_ONLINE_FRAME_END_ENGINE_FRAMES
                if host_decode_active
                else BRAWL_NO_HOST_DECODE_ENGINE_FRAMES
            )
        else:
            # Offline Brawl Online / EmissaryRecomp (gfPadReadThread 1 field), Brawlback,
            # and regular Project+ Dolphin all have 1 host engine frame (16.683 ms).
            eff_engine_frames = BRAWL_OFFLINE_ENGINE_FRAMES
    else:
        eff_engine_frames = 0

    refresh_hz = audit.primary_refresh_hz if audit is not None else 60.0
    breakdown = (
        compute_breakdown(
            primary,
            refresh_hz=refresh_hz,
            measured_active_delay_frames=measured_rb_delay,
            engine_pipeline_frames=eff_engine_frames,
        )
        if primary is not None
        else None
    )

    ov_dict = dict(overrides_applied or {})
    eff_vsync: bool | None = audit.vsync if audit is not None else None
    if "vsync" in ov_dict:
        v_raw = ov_dict["vsync"]
        if isinstance(v_raw, bool):
            eff_vsync = v_raw
        elif isinstance(v_raw, str):
            eff_vsync = v_raw.lower() in ("on", "true", "1", "fifo")
    eff_gfx = str(ov_dict.get("gfx_backend") or (audit.gfx_backend if audit else ""))
    eff_audio = str(ov_dict.get("audio_backend") or (audit.audio_backend if audit else ""))
    borderless_is_flip_default = eff_kind in ("brawl_online", "brawlback", "emissary_recomp")
    eff_borderless_or_win = (
        (
            (not audit.fullscreen)
            if borderless_is_flip_default
            else (not audit.fullscreen or audit.borderless_fullscreen)
        )
        if audit is not None
        else False
    )
    if "display_mode" in ov_dict:
        dm_low = str(ov_dict["display_mode"]).lower()
        eff_borderless_or_win = (dm_low == "windowed") if borderless_is_flip_default else (dm_low != "exclusive")
    eff_pacing = (
        bool(ov_dict["rollback_present_pacing"])
        if "rollback_present_pacing" in ov_dict
        else (audit.rollback_present_pacing if audit else True)
    )
    eff_imm_xfb = (
        bool(ov_dict["immediate_xfb"])
        if "immediate_xfb" in ov_dict
        else (audit.immediate_xfb if audit is not None else True)
    )
    bo_profile_frames = 1 if (eff_kind == "emissary_recomp" or eff_imm_xfb) else 0

    if rb_effective:
        cfg_online_delay = measured_rb_delay
    elif is_brawlback_target and audit is not None:
        cfg_online_delay = (
            max(0, int(audit.brawlback_override_delay))
            if audit.brawlback_override_enabled
            else 1
        )
    elif eff_kind in ("brawl_online", "emissary_recomp"):
        cfg_online_delay = brawl_online_delay_for_ping(
            audit.online_input_delay if audit is not None else 0,
            40.0,
            engine_profile_frames=bo_profile_frames,
        )
    else:
        cfg_online_delay = 2

    setup_grade = (
        compute_setup_grade(
            primary,
            crt_reference_ms=crt_reference_ms,
            crt_reference_label=crt_reference_label,
            measured_delay_frames=measured_rb_delay,
            configured_online_delay_frames=cfg_online_delay,
            host_decode_active=host_decode_active,
            is_active_rollback=rb_effective,
            engine_pipeline_frames=eff_engine_frames,
            refresh_hz=refresh_hz,
            vsync_enabled=eff_vsync,
            gfx_backend=eff_gfx,
            audio_backend=eff_audio,
            borderless_or_windowed=eff_borderless_or_win,
            install_kind=eff_kind,
        )
        if primary is not None
        else None
    )

    if primary is not None and include_online_projections:
        # Normalize projection base back to raw offline 0f latency (base_0f + 1f pad thread)
        # if this run already had verified active rollback delay.
        if rb_effective and eff_kind == "brawl_online" and host_decode_active:
            proj_base_ms = primary.average80_ms - ((measured_rb_delay - 1) * FRAME_MS)
        else:
            proj_base_ms = primary.average80_ms - (measured_rb_delay * FRAME_MS)
        if is_brawlback_target:
            projections = build_brawlback_projections(
                proj_base_ms,
                latency_mode=(audit.brawlback_latency_mode if audit else "") or "safe",
                override_enabled=audit.brawlback_override_enabled if audit else False,
                override_delay=audit.brawlback_override_delay if audit else 1,
                override_rollback=audit.brawlback_override_rollback if audit else 5,
                crt_reference_ms=crt_reference_ms,
                target_emulator=target_emulator,
                stage_label=stage_label,
            )
        else:
            projections = build_brawl_online_projections(
                proj_base_ms,
                configured_input_delay=audit.online_input_delay if audit else 0,
                rollback_present_pacing=eff_pacing,
                crt_reference_ms=crt_reference_ms,
                target_emulator=target_emulator,
                stage_label=stage_label,
                engine_profile_frames=bo_profile_frames,
                configured_offline_delay_frames=(
                    audit.online_offline_input_delay
                    if (audit is not None and eff_kind in ("brawl_online", "emissary_recomp"))
                    else 0
                ),
            )
    else:
        projections = []
    waveforms_nits = (
        convert_waveforms_to_nits(
            capture.waveforms,
            capture.dynamic_data.photo_config_id,
            capture.static_data.board_revision_bcd,
        )
        if (capture.waveforms and capture.static_data.board_revision_bcd > 0)
        else []
    )
    diagnostics = (
        compute_diagnostics(
            primary,
            breakdown,
            crt_reference_ms=crt_reference_ms,
            is_active_rollback=rb_effective,
        )
        if primary is not None
        else []
    )
    if is_active_rb and not rb_effective:
        detail_msg = (
            str(rollback_session.get("status_detail") or "")
            if isinstance(rollback_session, dict)
            else ""
        )
        diagnostics.insert(
            0,
            {
                "severity": "warn",
                "title": "Active rollback session was not verified running",
                "detail": (
                    f"{detail_msg} Delay normalization was skipped so this capture is graded as an unshifted baseline."
                ).strip(),
            },
        )
    if present_telemetry is not None:
        diagnostics.extend(present_telemetry_diagnostics(present_telemetry))
    notes = list(extra_notes or [])
    if len(analyses) > 1 and primary is not None:
        summary_parts = [
            f"Run #{i + 1}: n={a.nb_measures}, {a.average80_ms:.2f} ms"
            for i, a in enumerate(analyses)
        ]
        notes.append(
            f"Session recorded {len(analyses)} runs ({'; '.join(summary_parts)}). "
            f"Primary summary shows Run #{primary_idx + 1} (highest sample count); "
            f"monitor waveforms reflect the latest run with saved charts."
        )
    notes.append(
        "CRT reference baseline defaults to Project+ 3.2.1 Wii + CRT best pad phase "
        "(67.2 ms = 4.03f; mean pad phase across random Wii boot offsets is 79.0 ms = 4.73f; "
        "Melee Console + CRT + PDF is 58.2 ms). Override with --crt-reference-ms if you have "
        "measured your own Wii + CRT reference."
    )
    return FullLagReport(
        tool_version=__version__,
        target_emulator=target_emulator,
        crt_reference_ms=crt_reference_ms,
        crt_reference_label=crt_reference_label,
        primary_run_index=primary_idx,
        run_analyses=analyses,
        breakdown=breakdown,
        online_projections=projections,
        audit=audit,
        capture=capture,
        waveforms_nits=waveforms_nits,
        diagnostics=diagnostics,
        present_telemetry=present_telemetry.to_dict() if present_telemetry else None,
        setup_grade=setup_grade,
        overrides_applied=ov_dict,
        rollback_session=dict(rollback_session) if isinstance(rollback_session, dict) else None,
        notes=notes,
    )


def unique_output_stem(output_dir: Path, base_stem: str) -> str:
    """Return a non-colliding filename stem inside output_dir (checks .json and .html)."""
    stem = base_stem
    idx = 2
    while (output_dir / f"{stem}.json").exists() or (output_dir / f"{stem}.html").exists():
        stem = f"{base_stem}-{idx}"
        idx += 1
    return stem


def run_lag_test(
    opts: RunOptions,
    *,
    client: AdapterClient | None = None,
    log: Callable[[str], None] = print,
) -> tuple[FullLagReport, Path, Path]:
    """Execute a complete Project+ lag test and write JSON + HTML reports."""
    if not math.isfinite(opts.crt_reference_ms) or opts.crt_reference_ms <= 0.0:
        raise ValueError(f"crt_reference_ms must be a positive finite number, got {opts.crt_reference_ms!r}")
    rb_mode = str(opts.rollback_mode or "offline").strip().lower()
    if rb_mode not in VALID_ROLLBACK_MODES:
        raise ValueError(f"Invalid rollback_mode {rb_mode!r}; choose from {', '.join(VALID_ROLLBACK_MODES)}.")
    if isinstance(opts.rollback_delay_frames, bool) or not (0 <= int(opts.rollback_delay_frames) <= 10):
        raise ValueError(f"rollback_delay_frames must be between 0 and 10, got {opts.rollback_delay_frames!r}")
    if isinstance(opts.rollback_window, bool) or not (1 <= int(opts.rollback_window) <= 10):
        raise ValueError(f"rollback_window must be between 1 and 10, got {opts.rollback_window!r}")
    rb_delay = int(opts.rollback_delay_frames)
    rb_window = int(opts.rollback_window)

    preset = resolve_stage_preset(opts.stage_preset)
    install = resolve_install(opts)
    is_emissary = install.kind == "emissary_recomp"
    is_active_rb = rb_mode == "active_rollback"
    will_launch = not opts.skip_dolphin_launch and not opts.mock_adapter

    if is_active_rb and install.kind not in ("brawl_online", "brawlback"):
        if install.kind == "emissary_recomp":
            raise ValueError(
                "Active Rollback peer-delay test mode is supported on Brawl Online Dolphin and Brawlback Dolphin. "
                "EmissaryRecomp exposes local synctest only (no localhost gprb_connect peer-delay hook); "
                "use Offline Baseline (0f) with Per-Run Tuning Overrides and Online Projections on EmissaryRecomp."
            )
        raise ValueError(
            "Active Rollback test mode requires Brawl Online Dolphin or Brawlback Dolphin; "
            "use Offline Baseline (0f) for standalone Project+ Dolphin."
        )
    if is_active_rb and install.kind == "brawl_online" and not opts.auto_boot:
        raise ValueError(
            "Brawl Online Active Rollback requires auto-boot enabled so the headless localhost P2 peer "
            "enters the same match automatically."
        )

    # Validate required emulator/game paths BEFORE preparing temp dirs or arming USB!
    if will_launch:
        if is_emissary:
            missing_em = []
            if install.dolphin_exe is None or not install.dolphin_exe.is_file():
                missing_em.append("EmissaryRecomp executable (WiiCompiled.exe)")
            if install.user_dir is None or not install.user_dir.is_dir():
                missing_em.append("EmissaryRecomp UserData folder")
            elif not (install.user_dir / "Codes" / "RSBE01.gct").is_file():
                missing_em.append("EmissaryRecomp UserData/Codes/RSBE01.gct")
            if install.emissary_game_dir is None or not install.emissary_game_dir.exists():
                missing_em.append("Brawl disc image (.iso) or extracted game/DATA folder")
            if install.sd_raw is None or not install.sd_raw.is_file():
                missing_em.append("sd.raw image")
            if missing_em:
                raise FileNotFoundError(
                    f"Cannot launch EmissaryRecomp - missing required paths: {', '.join(missing_em)}. "
                    "Pass them explicitly via CLI flags or install EmissaryRecomp in Brawl Online."
                )
        else:
            missing = [
                name
                for name, val in (
                    ("Dolphin executable", install.dolphin_exe),
                    ("Project+ Launcher .dol", install.launcher_dol),
                    ("Brawl ISO", install.brawl_iso),
                    ("sd.raw image", install.sd_raw),
                )
                if val is None or not val.is_file()
            ]
            if missing:
                install_hint = (
                    "install Brawlback Client"
                    if install.kind == "brawlback"
                    else "install Brawl Online"
                )
                raise FileNotFoundError(
                    f"Cannot launch Dolphin - missing required paths: {', '.join(missing)}. "
                    f"Pass them explicitly via CLI flags or {install_hint}."
                )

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

    overrides_summary = opts.overrides.to_summary_dict(install.kind) if opts.overrides else {}
    eff_bo_pacing = (
        opts.overrides.rollback_present_pacing
        if (opts.overrides and opts.overrides.rollback_present_pacing is not None)
        else (audit.rollback_present_pacing if audit is not None else True)
    )

    rb_lock = threading.Lock()
    rollback_session: dict[str, Any] | None = None
    if is_active_rb:
        if install.kind == "brawl_online":
            rollback_session = {
                "mode": "active_rollback",
                "engine": "brawl_online_gprb",
                "engine_label": "Brawl Online Gprb::Session",
                "delay_frames": rb_delay,
                "present_pacing": bool(eff_bo_pacing),
                "host_decode_active": True,
                "verified_running": False,
                "mock_preview": bool(opts.mock_adapter),
                "status_detail": (
                    "Mock active-rollback preview (Brawl Online Gprb::Session)."
                    if opts.mock_adapter
                    else "Connecting localhost P1 + P2 Gprb::Session..."
                ),
            }
        else:
            rollback_session = {
                "mode": "active_rollback",
                "engine": "brawlback_gekkonet",
                "engine_label": "Brawlback GekkoNet (vi_begin_field)",
                "delay_frames": rb_delay,
                "rollback_window": rb_window,
                "stress_test": bool(opts.rollback_stress),
                "host_decode_active": False,
                "verified_running": False,
                "mock_preview": bool(opts.mock_adapter),
                "status_detail": (
                    "Mock active-rollback preview (Brawlback GekkoNet)."
                    if opts.mock_adapter
                    else "Launching Brawlback test_solo GekkoNet session..."
                ),
            }

    # Prepare isolated temp runtime BEFORE arming the physical USB adapter so any
    # GCT/hard-link/permission failure aborts cleanly without touching USB.
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    launch_cmd: list[str] | None = None
    launch_cwd: str | None = None
    launch_env: dict[str, str] | None = None
    peer_cmd: list[str] | None = None
    peer_env: dict[str, str] | None = None
    bo_ports: tuple[int, int, int, int] | None = None  # (h1, h2, u1_udp, u2_udp)
    bb_rendezvous: _LocalBrawlbackRendezvous | None = None
    bb_log_path: Path | None = None

    if will_launch:
        tmp_prefix = "pplus-lag-test-emissary-" if is_emissary else "pplus-lag-test-"
        tmp_ctx = tempfile.TemporaryDirectory(prefix=tmp_prefix, ignore_cleanup_errors=True)
        try:
            if is_emissary:
                assert (
                    install.dolphin_exe
                    and install.user_dir
                    and install.emissary_game_dir
                    and install.sd_raw
                )
                ov_msg = f", overrides: {overrides_summary}" if overrides_summary else ""
                log(
                    f"Step 1/4: Preparing zero-copy EmissaryRecomp runtime "
                    f"(stage: {preset.label}, volatile read-only sd.raw{ov_msg})..."
                )
                exe_path, recomp_dir, env_overrides = prepare_isolated_emissary_dir(
                    install.dolphin_exe,
                    install.user_dir,
                    Path(tmp_ctx.name),
                    emissary_game_dir=install.emissary_game_dir,
                    sd_raw=install.sd_raw,
                    stage_preset=preset.key,
                    use_real_adapter=True,
                    auto_boot=opts.auto_boot,
                    suppress_pause=opts.suppress_pause,
                    overrides=opts.overrides,
                )
                launch_cmd = [str(exe_path)]
                launch_cwd = str(recomp_dir)
                launch_env = dict(os.environ)
                launch_env.update(env_overrides)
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

                ov_msg = f", overrides: {overrides_summary}" if overrides_summary else ""
                if is_active_rb and install.kind == "brawlback":
                    netplay_dol = install.launcher_dol
                    for cand in (
                        install.launcher_dol.parent / "Project+ Netplay Launcher.dol",
                        (install.user_dir / "Launcher" / "Project+ Netplay Launcher.dol")
                        if install.user_dir
                        else None,
                    ):
                        if cand is not None and cand.is_file():
                            netplay_dol = cand
                            break
                    log(
                        f"Step 1/4: Preparing Brawlback Active Rollback session "
                        f"(delay={rb_delay}f, rollback={rb_window}f, stage: {preset.label}{ov_msg})..."
                    )
                    tmp_user = Path(tmp_ctx.name) / "User"
                    prepare_isolated_user_dir(
                        install.user_dir,
                        tmp_user,
                        launcher_dol=netplay_dol,
                        brawl_iso=install.brawl_iso,
                        sd_raw=install.sd_raw,
                        stage_preset=preset.key,
                        use_real_adapter=True,
                        auto_boot=opts.auto_boot,
                        suppress_pause=opts.suppress_pause,
                        gfx_backend=bb_gfx,
                        fullscreen=bb_fs,
                        internal_resolution=bb_ir,
                        aspect_ratio=bb_ar,
                        overrides=opts.overrides,
                        copy_launcher_dir=True,
                        allow_brawl_online_keys=False,
                    )
                    _update_ini_file(
                        tmp_user / "Config" / "Logger.ini",
                        {
                            "Options": {
                                "Verbosity": "3",
                                "WriteToFile": "True",
                                "WriteToConsole": "False",
                                "WriteToWindow": "False",
                            },
                            "Logs": {"NETPLAY": "True"},
                        },
                    )
                    bb_log_path = tmp_user / "Logs" / "dolphin.log"
                    bb_rendezvous = _LocalBrawlbackRendezvous()
                    rv_port = bb_rendezvous.start()
                    eff_bb_gfx = (
                        opts.overrides.gfx_backend
                        if (opts.overrides and opts.overrides.gfx_backend)
                        else (bb_gfx or "Vulkan")
                    )
                    eff_bb_ir = (
                        opts.overrides.internal_resolution
                        if (opts.overrides and opts.overrides.internal_resolution is not None)
                        else (bb_ir if bb_ir is not None else 2)
                    )
                    if opts.overrides and opts.overrides.display_mode:
                        eff_bb_fs = opts.overrides.display_mode != "windowed"
                    else:
                        eff_bb_fs = True if bb_fs is None else bool(bb_fs)
                    ticket = build_brawlback_active_rollback_ticket(
                        rendezvous_port=rv_port,
                        brawl_iso=install.brawl_iso,
                        sd_raw=install.sd_raw,
                        status_path=Path(tmp_ctx.name) / "brawlback-status.json",
                        delay_frames=rb_delay,
                        rollback_window=rb_window,
                        stress_test=opts.rollback_stress,
                        video_backend=eff_bb_gfx,
                        internal_resolution=eff_bb_ir,
                        aspect_ratio=bb_ar if bb_ar is not None else 5,
                        start_fullscreen=eff_bb_fs,
                    )
                    ticket_path = Path(tmp_ctx.name) / "brawlback-ticket.json"
                    ticket_path.write_text(
                        json.dumps(ticket, indent=2, allow_nan=False), encoding="utf-8"
                    )
                    launch_cmd = [
                        str(install.dolphin_exe),
                        "-u",
                        str(tmp_user),
                        f"--brawlback-ticket={ticket_path}",
                    ]
                elif is_active_rb and install.kind == "brawl_online":
                    h1, h2 = _alloc_distinct_loopback_ports(socket.SOCK_STREAM, 2)
                    u1_udp, u2_udp = _alloc_distinct_loopback_ports(socket.SOCK_DGRAM, 2)
                    bo_ports = (h1, h2, u1_udp, u2_udp)
                    log(
                        f"Step 1/4: Preparing Brawl Online Active Rollback session "
                        f"(P1 + headless localhost P2, delay={rb_delay}f, "
                        f"RollbackPresentPacing={'On' if eff_bo_pacing else 'Off'}, stage: {preset.label}{ov_msg})..."
                    )
                    tmp_u1 = Path(tmp_ctx.name) / "UserP1"
                    tmp_u2 = Path(tmp_ctx.name) / "UserP2"
                    prepare_isolated_user_dir(
                        install.user_dir,
                        tmp_u1,
                        launcher_dol=install.launcher_dol,
                        brawl_iso=install.brawl_iso,
                        sd_raw=install.sd_raw,
                        stage_preset=preset.key,
                        use_real_adapter=True,
                        auto_boot=opts.auto_boot,
                        suppress_pause=opts.suppress_pause,
                        overrides=opts.overrides,
                        allow_brawl_online_keys=True,
                    )
                    p2_overrides = SettingOverrides(
                        gfx_backend="Null",
                        display_mode="windowed",
                        audio_backend="No Audio Output",
                    )
                    prepare_isolated_user_dir(
                        install.user_dir,
                        tmp_u2,
                        launcher_dol=install.launcher_dol,
                        brawl_iso=install.brawl_iso,
                        sd_raw=install.sd_raw,
                        stage_preset=preset.key,
                        use_real_adapter=False,
                        auto_boot=opts.auto_boot,
                        suppress_pause=opts.suppress_pause,
                        overrides=p2_overrides,
                        copy_caches=False,
                        allow_brawl_online_keys=True,
                    )
                    launch_cmd = [
                        str(install.dolphin_exe),
                        "-u",
                        str(tmp_u1),
                        "-b",
                        "--harness-port",
                        str(h1),
                        "-e",
                        str(install.launcher_dol),
                    ]
                    peer_cmd = [
                        str(install.dolphin_exe),
                        "-u",
                        str(tmp_u2),
                        "-b",
                        "--harness-port",
                        str(h2),
                        "-e",
                        str(install.launcher_dol),
                    ]
                    peer_env = dict(os.environ)
                    peer_env["SDL_JOYSTICK_HIDAPI_GAMECUBE"] = "0"
                    peer_env["SDL_JOYSTICK_HIDAPI"] = "0"
                else:
                    log(
                        f"Step 1/4: Preparing isolated Dolphin User directory "
                        f"(stage: {preset.label}, read-only sd.raw{ov_msg})..."
                    )
                    tmp_user = Path(tmp_ctx.name) / "User"
                    prepare_isolated_user_dir(
                        install.user_dir,
                        tmp_user,
                        launcher_dol=install.launcher_dol,
                        brawl_iso=install.brawl_iso,
                        sd_raw=install.sd_raw,
                        stage_preset=preset.key,
                        use_real_adapter=True,
                        auto_boot=opts.auto_boot,
                        suppress_pause=opts.suppress_pause,
                        gfx_backend=bb_gfx,
                        fullscreen=bb_fs,
                        internal_resolution=bb_ir,
                        aspect_ratio=bb_ar,
                        overrides=opts.overrides,
                        allow_brawl_online_keys=(install.kind == "brawl_online"),
                    )
                    launch_cmd = [
                        str(install.dolphin_exe),
                        "-u",
                        str(tmp_user),
                        "-b",
                        "-e",
                        str(install.launcher_dol),
                    ]
        except BaseException:
            if bb_rendezvous is not None:
                bb_rendezvous.stop()
            tmp_ctx.cleanup()
            raise

    adapter: AdapterClient = (
        client
        if client is not None
        else (MockAdapterClient() if opts.mock_adapter else LibUsbAdapterClient())
    )

    mode_switch_state: ModeSwitchState | None = None
    capture: AdapterCapture | None = None
    present_telemetry: PresentTelemetrySummary | None = None
    try:
        try:
            if not opts.mock_adapter:
                running = detect_running_emulators()
                if running:
                    log(
                        "Warning: Detected running app(s) that may hold the Lossless Adapter USB interface: "
                        + ", ".join(running)
                        + ". Close them if USB connection fails."
                    )
            ensure_fn = getattr(adapter, "ensure_lag_test_mode", None)
            if opts.auto_switch_mode and not opts.mock_adapter and callable(ensure_fn):
                log("Step 2/4: Checking Lossless Adapter mode (auto-switching into stock Slippi Lag Test mode if needed)...")
                mode_switch_state = ensure_fn(log=log)
            else:
                log("Step 2/4: Connecting to Lossless Adapter (RAM-only lag-test mode, zero flash writes)...")
            adapter.connect()
            try:
                static_info = adapter.get_static_data()
                log(
                    f"  Adapter ready: board rev {static_info.board_revision_str}, "
                    f"lag-test firmware v{static_info.program_version_str}"
                )
                rt_cfg = LagTestRuntimeConfig(
                    dont_use_variance_reduction=0 if opts.use_variance_reduction else 1,
                    trigger_init_sequence_with_a_button_press=0,
                    milliseconds_to_wait_to_trigger_init_sequence=1000,
                    dont_turn_off_slippi_delay_during_test=0,
                    await_button_press_after_match_start=1 if opts.await_button_press else 0,
                )
                adapter.send_runtime_config(rt_cfg)
                adapter.launch_lag_test()
            finally:
                # Release USB interface so Dolphin / EmissaryRecomp can open the GameCube adapter cleanly.
                adapter.close()

            if will_launch and launch_cmd is not None:
                if is_emissary:
                    emu_name = "Project+ EmissaryRecomp"
                elif install.kind == "brawlback":
                    emu_name = "Brawlback Dolphin"
                else:
                    emu_name = "Project+ Dolphin"
                boot_hint = "~8s" if (is_emissary or is_active_rb) else "~5s"
                rb_note = (
                    f"\n  Active Rollback mode: wait for 'Active Rollback LIVE' (~8-10s) before pressing the adapter button."
                    if is_active_rb
                    else ""
                )
                log(
                    f"Step 3/4: Launching {emu_name}.{rb_note}\n"
                    f"  1. Wait {boot_hint} for the pure white full-screen match, then ~6s for the adapter's\n"
                    "     boot-rumble setup sequence (screen toggles black/white briefly during setup, then\n"
                    "     settles on steady pure white and the adapter LED turns solid WHITE).\n"
                    "  2. Hold the back of the adapter (photodiode hole) flat at vertical center (50% height)\n"
                    "     to the left or right of the tiny centered stage with minimal ambient light leak.\n"
                    "  3. Press the physical button on the Lossless Adapter ONCE to start the lag test\n"
                    "     (initial calibration flashes, then fast >10x/s flashing; look away if photosensitive).\n"
                    "     Hold steady for 20+ seconds.\n"
                    "  4. Press the adapter button AGAIN to stop flashing and save the run.\n"
                    f"  5. Close {emu_name} to collect results and generate your JSON + HTML report."
                )
                proc = subprocess.Popen(launch_cmd, cwd=launch_cwd, env=launch_env)
                proc_peer: subprocess.Popen[bytes] | None = None
                rb_stop = threading.Event()
                rb_thread: threading.Thread | None = None
                pm_rec: PresentMonRecorder | None = None
                try:
                    if peer_cmd is not None and bo_ports is not None:
                        peer_kwargs: dict[str, Any] = {
                            "env": peer_env,
                            "stdout": subprocess.DEVNULL,
                            "stderr": subprocess.DEVNULL,
                        }
                        if os.name == "nt" and hasattr(subprocess, "STARTUPINFO"):
                            si = subprocess.STARTUPINFO()
                            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                            si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
                            peer_kwargs["startupinfo"] = si
                        proc_peer = subprocess.Popen(peer_cmd, **peer_kwargs)
                        h1, h2, u1_udp, u2_udp = bo_ports

                        def _coord_bo_gprb() -> None:
                            try:
                                for hp in (h1, h2):
                                    dead = time.monotonic() + 14.0
                                    ready_h = False
                                    while not rb_stop.is_set() and time.monotonic() < dead:
                                        if proc.poll() is not None or (
                                            proc_peer is not None and proc_peer.poll() is not None
                                        ):
                                            return
                                        try:
                                            reply = _brawl_online_harness_rpc(hp, {"cmd": "status"}, timeout=1.0)
                                            if reply.get("ok") is True:
                                                ready_h = True
                                                break
                                        except (OSError, ValueError):
                                            time.sleep(0.2)
                                    if not ready_h:
                                        log("  Warning: Brawl Online harness port did not respond; rollback not armed.")
                                        with rb_lock:
                                            if rollback_session is not None:
                                                rollback_session["status_detail"] = "Harness port timeout."
                                        return
                                r1 = _brawl_online_harness_rpc(
                                    h1,
                                    {
                                        "cmd": "gprb_connect",
                                        "role": "host",
                                        "port": u1_udp,
                                        "host": "127.0.0.1",
                                        "remote_port": u2_udp,
                                        "delay": rb_delay,
                                    },
                                    timeout=3.0,
                                )
                                r2 = _brawl_online_harness_rpc(
                                    h2,
                                    {
                                        "cmd": "gprb_connect",
                                        "role": "join",
                                        "port": u2_udp,
                                        "host": "127.0.0.1",
                                        "remote_port": u1_udp,
                                        "delay": rb_delay,
                                    },
                                    timeout=3.0,
                                )
                                if r1.get("ok") is not True or r2.get("ok") is not True:
                                    err_msg = str(r1.get("error") or r2.get("error") or "unknown error")
                                    log(f"  Warning: Brawl Online gprb_connect failed ({err_msg}); rollback not armed.")
                                    with rb_lock:
                                        if rollback_session is not None:
                                            rollback_session["status_detail"] = f"gprb_connect rejected: {err_msg}"
                                    return
                                log(f"  Brawl Online localhost peer connected (delay={rb_delay}f); waiting for match start barrier...")
                                dead = time.monotonic() + 25.0
                                while not rb_stop.is_set() and time.monotonic() < dead:
                                    if proc.poll() is not None or (
                                        proc_peer is not None and proc_peer.poll() is not None
                                    ):
                                        return
                                    try:
                                        resp = _brawl_online_harness_rpc(h1, {"cmd": "gprb_status"}, timeout=2.0)
                                        res = resp.get("result", {}) if resp.get("ok") is True else {}
                                    except (OSError, ValueError):
                                        time.sleep(0.4)
                                        continue
                                    if isinstance(res, dict) and res.get("phase") == "running":
                                        with rb_lock:
                                            if rollback_session is not None:
                                                rollback_session["verified_running"] = True
                                                rollback_session["region_ranges"] = _safe_bounded_int(
                                                    res.get("region_ranges"), 0, 0, 100000
                                                )
                                                rollback_session["status_detail"] = (
                                                    f"Verified live Gprb::Session running (delay={rb_delay}f, "
                                                    f"PadsHostDecoded active, RollbackPresentPacing={'On' if eff_bo_pacing else 'Off'})."
                                                )
                                        log(
                                            f"  Active Rollback LIVE: Brawl Online Gprb::Session running "
                                            f"(delay={rb_delay}f, PadsHostDecoded active, "
                                            f"RollbackPresentPacing={'On' if eff_bo_pacing else 'Off'})."
                                        )
                                        return
                                    time.sleep(0.4)
                                with rb_lock:
                                    if rollback_session is not None and not rollback_session.get("verified_running"):
                                        rollback_session["status_detail"] = (
                                            "Gprb::Session connected; did not reach 'running' within 25s."
                                        )
                            except Exception as exc:
                                log(f"  Warning: Brawl Online rollback coordinator error: {exc}")

                        rb_thread = threading.Thread(target=_coord_bo_gprb, name="pplus-bo-gprb", daemon=True)
                        rb_thread.start()
                    elif bb_log_path is not None and is_active_rb:

                        def _watch_bb_gekkonet() -> None:
                            dead = time.monotonic() + 20.0
                            while not rb_stop.is_set() and time.monotonic() < dead:
                                if proc.poll() is not None:
                                    return
                                if bb_log_path is not None and bb_log_path.is_file():
                                    try:
                                        txt = bb_log_path.read_text(encoding="utf-8", errors="replace")
                                    except OSError:
                                        txt = ""
                                    if "GekkoNet: Started project-plus" in txt:
                                        with rb_lock:
                                            if rollback_session is not None:
                                                rollback_session["verified_running"] = True
                                                rollback_session["status_detail"] = (
                                                    f"Verified live Brawlback GekkoNet UDP session "
                                                    f"(delay={rb_delay}f, rollback_window={rb_window}f, vi_begin_field)."
                                                )
                                        log(
                                            f"  Active Rollback LIVE: Brawlback GekkoNet session running "
                                            f"(delay={rb_delay}f, rollback_window={rb_window}f, vi_begin_field)."
                                        )
                                        return
                                time.sleep(0.4)

                        rb_thread = threading.Thread(target=_watch_bb_gekkonet, name="pplus-bb-watch", daemon=True)
                        rb_thread.start()

                    if opts.enable_presentmon:
                        pm_rec = PresentMonRecorder(
                            presentmon_exe=opts.presentmon_exe,
                            skip_initial_seconds=8.0 if is_active_rb else 5.0,
                        )
                        started = pm_rec.start(proc.pid)
                        if started or opts.presentmon_exe is not None or pm_rec.exe is not None:
                            log(f"  Telemetry: {pm_rec.status_message}")
                    rc = proc.wait()
                    if rc != 0:
                        log(f"  Note: {emu_name} exited with code {rc}; proceeding to collect adapter RAM results.")
                except BaseException:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=10)
                    raise
                finally:
                    rb_stop.set()
                    if proc_peer is not None:
                        try:
                            if proc_peer.poll() is None:
                                proc_peer.terminate()
                        except OSError:
                            pass
                    if pm_rec is not None:
                        try:
                            present_telemetry = pm_rec.stop_and_parse()
                            if present_telemetry is not None:
                                log(
                                    f"  PresentMon: {present_telemetry.primary_present_mode or 'n/a'} | "
                                    f"{present_telemetry.avg_fps:.1f} FPS (1% low {present_telemetry.fps_1pct_low:.1f}) | "
                                    f"p99 {present_telemetry.frame_time_p99_ms:.2f} ms"
                                )
                        except Exception as exc:
                            log(f"  Warning: PresentMon teardown error ({exc}).")
                    if proc_peer is not None:
                        try:
                            if proc_peer.poll() is None:
                                try:
                                    proc_peer.wait(timeout=5)
                                except subprocess.TimeoutExpired:
                                    proc_peer.kill()
                                    try:
                                        proc_peer.wait(timeout=5)
                                    except subprocess.TimeoutExpired:
                                        pass
                        except OSError:
                            pass
                    if rb_thread is not None and rb_thread.is_alive():
                        try:
                            rb_thread.join(timeout=3.5)
                        except RuntimeError:
                            pass
            else:
                log("Step 3/4: Skipping emulator launch (mock/dry-run mode).")
        finally:
            if bb_rendezvous is not None:
                bb_rendezvous.stop()
            if tmp_ctx is not None:
                try:
                    tmp_ctx.cleanup()
                except OSError as exc:
                    log(f"  Warning: temporary runtime cleanup deferred ({exc}).")

        log("Step 4/4: Reclaiming Lossless Adapter and reading RAM results...")
        deadline = time.monotonic() + opts.reclaim_timeout_s
        while True:
            try:
                adapter.connect()
                try:
                    capture = adapter.collect_capture()
                finally:
                    adapter.close()
                break
            except Exception:
                if time.monotonic() >= deadline or opts.mock_adapter:
                    raise
                time.sleep(0.4)
    finally:
        restore_fn = getattr(adapter, "restore_mode", None)
        if (
            mode_switch_state is not None
            and callable(restore_fn)
            and (
                mode_switch_state.switched_from_config_to_lag_test
                or mode_switch_state.switched_from_game_to_config
            )
        ):
            try:
                try:
                    restored_ok = restore_fn(
                        mode_switch_state, log=log, reclaim_timeout_s=opts.reclaim_timeout_s
                    )
                except TypeError:
                    restored_ok = restore_fn(mode_switch_state, log=log)
                if not restored_ok:
                    log(
                        "  Warning: could not auto-restore Lossless Adapter mode (adapter did not respond in time). "
                        "Click 'Restore Switch/Dolphin Mode' in the app before playing."
                    )
            except Exception as exc:
                log(
                    f"  Warning: could not auto-restore Lossless Adapter mode ({exc}). "
                    "Click 'Restore Switch/Dolphin Mode' in the app before playing."
                )
        elif (
            mode_switch_state is not None
            and mode_switch_state.initial_mode == "lag_test"
            and not opts.mock_adapter
        ):
            log(
                "  Note: Adapter started in Slippi Lag Test mode directly, so it was left in that mode. "
                "Click 'Restore Switch/Dolphin Mode' before playing."
            )

    assert capture is not None
    if opts.mock_adapter and is_active_rb:
        # Shift synthetic offline ticks directly in the capture so saved JSON roundtrips
        # cleanly through analyze, GUI import, and HTML regeneration (including delay=0 on
        # Brawl Online where PadsHostDecoded removes 1f relative to offline P+).
        net_frames = rb_delay - (1 if install.kind == "brawl_online" else 0)
        if net_frames != 0:
            shifted_runs: list[list[int]] = []
            for run_info, measures in zip(capture.runs, capture.measures_by_run):
                tick_ms = max(run_info.microseconds_between_adc_reads, 1) / 1000.0
                tick_delta = int(round((net_frames * FRAME_MS) / tick_ms))
                shifted_runs.append([max(1, int(m) + tick_delta) for m in measures])
            capture.measures_by_run = shifted_runs

    if install.kind == "brawl_online":
        target_label = f"Brawl Online Dolphin {install.version}".strip()
    elif install.kind == "brawlback":
        target_label = f"Brawlback Dolphin {install.version}".strip()
    elif install.kind == "emissary_recomp":
        target_label = f"EmissaryRecomp {install.version}".strip()
    else:
        target_label = "Project+ Dolphin"

    with rb_lock:
        rb_snapshot = dict(rollback_session) if isinstance(rollback_session, dict) else None

    extra_notes: list[str] = [
        f"Stage preset: {preset.label} (stage {preset.stage_id:#04x}, ASL {preset.asl_mask:#06x})."
    ]
    if overrides_summary:
        ov_text = ", ".join(f"{k}={v}" for k, v in overrides_summary.items())
        extra_notes.append(f"Isolated per-run setting overrides applied (saved config untouched): {ov_text}.")
    if rb_snapshot is not None:
        extra_notes.append(
            f"Active Rollback mode ({rb_snapshot['engine_label']}): "
            f"delay={rb_delay}f | {rb_snapshot.get('status_detail', '')}"
        )
    if opts.mock_adapter:
        extra_notes.append("Mock adapter capture (offline dry-run).")
    elif not capture.runs:
        diag_msg = diagnose_empty_capture(capture.core0_logs, capture.core1_logs)
        extra_notes.append(f"Empty capture diagnosis: {diag_msg}")
        log(f"  0 runs recorded. Diagnosis: {diag_msg}")
        if capture.core0_logs:
            log("  Adapter Core 0 log:")
            for entry in capture.core0_logs[-20:]:
                log(f"    {entry.format_line()}")
        if capture.core1_logs:
            log("  Adapter Core 1 log:")
            for entry in capture.core1_logs[-20:]:
                log(f"    {entry.format_line()}")
    else:
        log(
            f"  Collected {len(capture.runs)} run(s) "
            f"(Core 0 events: {len(capture.core0_logs)}, Core 1 events: {len(capture.core1_logs)})."
        )

    report = build_report_from_capture(
        capture,
        audit,
        target_emulator=target_label,
        install_kind=install.kind,
        crt_reference_ms=opts.crt_reference_ms,
        crt_reference_label=opts.crt_reference_label,
        include_online_projections=(install.kind in ("brawl_online", "brawlback", "emissary_recomp")),
        stage_label=preset.label,
        present_telemetry=present_telemetry,
        overrides_applied=overrides_summary,
        rollback_session=rb_snapshot,
        extra_notes=extra_notes,
    )

    opts.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H-%M-%S")
    stem = unique_output_stem(opts.output_dir, f"pplus-lag-test-{stamp}")
    json_path = opts.output_dir / f"{stem}.json"
    html_path = opts.output_dir / f"{stem}.html"
    json_path.write_text(json.dumps(report.to_dict(), indent=2, allow_nan=False), encoding="utf-8")
    html_path.write_text(render_html_report(report), encoding="utf-8")
    log(f"Saved JSON: {json_path}")
    log(f"Saved HTML: {html_path}")
    return report, json_path, html_path
