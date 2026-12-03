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
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .analysis import (
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    FullLagReport,
    analyze_run,
    build_brawl_online_projections,
    build_brawlback_projections,
    compute_breakdown,
    compute_diagnostics,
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
    detect_brawl_online_install,
    detect_brawlback_install,
    detect_emissary_recomp_install,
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


def _copy_if_exists(src: Path, dst: Path, *, ignore_names: tuple[str, ...] = ()) -> None:
    if not src.exists():
        return
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    elif src.is_dir():
        ignore = shutil.ignore_patterns(*ignore_names) if ignore_names else None
        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)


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
) -> Path:
    """Populate a temporary Dolphin User directory for a clean lag-test run.

    Copies user Config/Shaders/Cache/Wii (excluding ``sd.raw`` to avoid copying
    2 GB), preserves only allowlisted safe ``[Core]`` GameSettings keys (such as
    Brawlback's ``GPUDeterminismMode`` and ``MMU`` without allowing LocalGame
    overrides of SD writes, adapters, or third-party patches), points
    ``WiiSDCardPath`` read-only at ``sd_raw``, optionally mirrors client launch
    overrides (e.g. Brawlback graphics settings), configures GC adapter ports +
    rumble when ``use_real_adapter=True`` (or virtual pad when False), and
    installs the lag-test ``[OnFrame]`` GameSettings INI files.
    """
    target_user_dir.mkdir(parents=True, exist_ok=True)
    if source_user_dir is not None and source_user_dir.is_dir():
        _copy_if_exists(source_user_dir / "Config", target_user_dir / "Config")
        _copy_if_exists(source_user_dir / "Cache", target_user_dir / "Cache")
        _copy_if_exists(source_user_dir / "Shaders", target_user_dir / "Shaders")
        # Copy Wii NAND metadata/SYSCONF but NEVER copy the 2 GB sd.raw image!
        _copy_if_exists(
            source_user_dir / "Wii",
            target_user_dir / "Wii",
            ignore_names=("sd.raw", "*.raw"),
        )

    dolphin_updates: dict[str, dict[str, str]] = {
        "Analytics": {"Enabled": "False", "PermissionAsked": "True"},
        "AutoUpdate": {"CheckForUpdates": "False"},
        "Interface": {"ConfirmStop": "False", "OnScreenDisplayMessages": "False"},
        "Online": {"UPnP": "False"},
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
        },
    }
    if gfx_backend:
        dolphin_updates["Core"]["GFXBackend"] = gfx_backend
    if fullscreen is not None:
        dolphin_updates["Display"] = {"Fullscreen": "True" if fullscreen else "False"}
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

    gfx_settings_updates: dict[str, str] = {}
    if (
        isinstance(internal_resolution, int)
        and not isinstance(internal_resolution, bool)
        and 1 <= internal_resolution <= 12
    ):
        gfx_settings_updates["InternalResolution"] = str(internal_resolution)
    if (
        isinstance(aspect_ratio, int)
        and not isinstance(aspect_ratio, bool)
        and 0 <= aspect_ratio <= 5
    ):
        gfx_settings_updates["AspectRatio"] = str(aspect_ratio)
    if gfx_settings_updates:
        _update_ini_file(target_user_dir / "Config" / "GFX.ini", {"Settings": gfx_settings_updates})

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
    for fname in ("dsp_coef.bin", "cacert.pem", "initial_pipeline_cache.db"):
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

    # Copy warm shader/pipeline caches (~1-2 MB) and auto graphics API preference
    src_cache = source_user_dir / "Cache"
    if src_cache.is_dir():
        (ud / "Cache").mkdir(parents=True, exist_ok=True)
        for cache_name in ("pipeline_cache.bin", "shader_cache_d3d12.bin"):
            cf = src_cache / cache_name
            if cf.is_file():
                shutil.copy2(cf, ud / "Cache" / cache_name)
    auto_api_file = source_user_dir / "automatic-graphics-api.txt"
    if auto_api_file.is_file():
        shutil.copy2(auto_api_file, ud / "automatic-graphics-api.txt")

    # Preserve the user's real Config.toml video/audio settings while pinning dvd_root read-only
    src_cfg = source_user_dir / "Config.toml"
    existing_cfg = src_cfg.read_text(encoding="utf-8-sig", errors="replace") if src_cfg.is_file() else ""
    dvd_posix = str(emissary_game_dir.resolve()).replace("\\", "/")
    updated_cfg = _set_toml_values(
        existing_cfg,
        {
            "paths": {"dvd_root": json.dumps(dvd_posix)},
        },
    )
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

    # Minimal offline Brawl Online core config: GC adapter on all 4 ports, no Online/user.json
    core_updates: dict[str, dict[str, str]] = {
        "Analytics": {"Enabled": "False", "PermissionAsked": "True"},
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
    crt_reference_label: str = "Est. P+ Wii + CRT (58.2 + 1f)"
    await_button_press: bool = False
    use_variance_reduction: bool = True
    auto_boot: bool = True
    suppress_pause: bool = True
    mock_adapter: bool = False
    skip_dolphin_launch: bool = False
    reclaim_timeout_s: float = 10.0
    enable_presentmon: bool = True
    presentmon_exe: Path | None = None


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
    crt_reference_label: str = "Est. P+ Wii + CRT (58.2 + 1f)",
    include_online_projections: bool = True,
    stage_label: str = "selected stage",
    present_telemetry: PresentTelemetrySummary | None = None,
    extra_notes: list[str] | None = None,
) -> FullLagReport:
    """Analyze all runs in an AdapterCapture and assemble a FullLagReport."""
    analyses = [
        analyze_run(run_info, measures, added_delay_frames=0)
        for run_info, measures in zip(capture.runs, capture.measures_by_run)
    ]
    primary_idx = max(range(len(analyses)), key=lambda i: analyses[i].nb_measures, default=0)
    primary = analyses[primary_idx] if analyses else None

    refresh_hz = audit.primary_refresh_hz if audit is not None else 60
    breakdown = compute_breakdown(primary, refresh_hz=refresh_hz) if primary is not None else None
    if install_kind is not None:
        is_brawlback_target = install_kind == "brawlback"
    elif audit is not None:
        is_brawlback_target = audit.install_kind == "brawlback"
    else:
        is_brawlback_target = "brawlback" in (target_emulator or "").lower()
    if primary is not None and include_online_projections:
        if is_brawlback_target:
            projections = build_brawlback_projections(
                primary.average80_ms,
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
                primary.average80_ms,
                configured_input_delay=audit.online_input_delay if audit else 0,
                rollback_present_pacing=audit.rollback_present_pacing if audit else True,
                crt_reference_ms=crt_reference_ms,
                target_emulator=target_emulator,
                stage_label=stage_label,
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
        compute_diagnostics(primary, breakdown, crt_reference_ms=crt_reference_ms)
        if primary is not None
        else []
    )
    if present_telemetry is not None:
        diagnostics.extend(present_telemetry_diagnostics(present_telemetry))
    notes = list(extra_notes or [])
    notes.append(
        "CRT reference baseline defaults to Melee CRT (58.2 ms) + 1 frame (~74.9 ms) for Brawl's "
        "offline async pad queue. Override with --crt-reference-ms if you have measured your own "
        "Wii + CRT reference."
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
    preset = resolve_stage_preset(opts.stage_preset)
    install = resolve_install(opts)
    is_emissary = install.kind == "emissary_recomp"
    will_launch = not opts.skip_dolphin_launch and not opts.mock_adapter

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

    # Prepare isolated temp runtime BEFORE arming the physical USB adapter so any
    # GCT/hard-link/permission failure aborts cleanly without touching USB.
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    launch_cmd: list[str] | None = None
    launch_cwd: str | None = None
    launch_env: dict[str, str] | None = None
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
                log(
                    f"Step 1/4: Preparing zero-copy EmissaryRecomp runtime "
                    f"(stage: {preset.label}, volatile read-only sd.raw)..."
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
                log(
                    f"Step 1/4: Preparing isolated Dolphin User directory "
                    f"(stage: {preset.label}, read-only sd.raw)..."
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
            tmp_ctx.cleanup()
            raise

    adapter: AdapterClient = (
        client
        if client is not None
        else (MockAdapterClient() if opts.mock_adapter else LibUsbAdapterClient())
    )

    try:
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

        present_telemetry: PresentTelemetrySummary | None = None
        if will_launch and launch_cmd is not None:
            if is_emissary:
                emu_name = "Project+ EmissaryRecomp"
            elif install.kind == "brawlback":
                emu_name = "Brawlback Dolphin"
            else:
                emu_name = "Project+ Dolphin"
            boot_hint = "~8s" if is_emissary else "~5s"
            log(
                f"Step 3/4: Launching {emu_name}.\n"
                f"  1. Wait {boot_hint} for the solid white screen, then ~6s for the boot-rumble handshake\n"
                "     and adapter init sequence to finish (screen may toggle black/white during init).\n"
                "  2. Hold the back of the adapter (photodiode hole) against the vertical center of\n"
                "     your display.\n"
                "  3. Press the adapter button ONCE to start flashing (WARNING: screen flashes >10x/s;\n"
                "     look away if photosensitive). Hold steady for 20+ seconds.\n"
                "  4. Press the adapter button AGAIN to stop flashing and save the run.\n"
                f"  5. Close {emu_name} to collect results and generate your JSON + HTML report."
            )
            proc = subprocess.Popen(launch_cmd, cwd=launch_cwd, env=launch_env)
            pm_rec: PresentMonRecorder | None = None
            try:
                if opts.enable_presentmon:
                    pm_rec = PresentMonRecorder(presentmon_exe=opts.presentmon_exe, skip_initial_seconds=5.0)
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
                if pm_rec is not None:
                    present_telemetry = pm_rec.stop_and_parse()
                    if present_telemetry is not None:
                        log(
                            f"  PresentMon: {present_telemetry.primary_present_mode or 'n/a'} | "
                            f"{present_telemetry.avg_fps:.1f} FPS (1% low {present_telemetry.fps_1pct_low:.1f}) | "
                            f"p99 {present_telemetry.frame_time_p99_ms:.2f} ms"
                        )
        else:
            log("Step 3/4: Skipping emulator launch (mock/dry-run mode).")
    finally:
        if tmp_ctx is not None:
            try:
                tmp_ctx.cleanup()
            except OSError as exc:
                log(f"  Warning: temporary runtime cleanup deferred ({exc}).")

    log("Step 4/4: Reclaiming Lossless Adapter and reading RAM results...")
    deadline = time.monotonic() + opts.reclaim_timeout_s
    capture: AdapterCapture | None = None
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

    assert capture is not None
    if install.kind == "brawl_online":
        target_label = f"Brawl Online Dolphin {install.version}".strip()
    elif install.kind == "brawlback":
        target_label = f"Brawlback Dolphin {install.version}".strip()
    elif install.kind == "emissary_recomp":
        target_label = f"EmissaryRecomp {install.version}".strip()
    else:
        target_label = "Project+ Dolphin"

    extra_notes: list[str] = [
        f"Stage preset: {preset.label} (stage {preset.stage_id:#04x}, ASL {preset.asl_mask:#06x})."
    ]
    if opts.mock_adapter:
        extra_notes.append("Mock adapter capture (offline dry-run).")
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
