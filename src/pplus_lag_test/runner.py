"""Isolated Dolphin session manager and end-to-end lag-test orchestrator.

Creates a lightweight temporary Dolphin User directory that inherits the user's
real graphics/audio/shader configuration while pointing read-only at their
existing ``sd.raw`` (avoiding a 2 GB SD image copy) and installing the Project+
3.2.1 lag-test ``[OnFrame]`` GameSettings INI files.
"""

from __future__ import annotations

import json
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
    compute_breakdown,
    compute_diagnostics,
    convert_waveforms_to_nits,
    render_html_report,
)
from .config_audit import (
    AuditReport,
    DolphinInstall,
    audit_dolphin_setup,
    detect_brawl_online_install,
)
from .payload import write_rsbe01_ini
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


def prepare_isolated_user_dir(
    source_user_dir: Path | None,
    target_user_dir: Path,
    *,
    launcher_dol: Path,
    brawl_iso: Path,
    sd_raw: Path,
    use_real_adapter: bool = True,
    auto_boot: bool = True,
    suppress_pause: bool = True,
) -> Path:
    """Populate a temporary Dolphin User directory for a clean lag-test run.

    Copies user Config/Shaders/Cache/Wii (excluding ``sd.raw`` to avoid copying
    2 GB), points ``WiiSDCardPath`` read-only at ``sd_raw``, configures GC
    adapter ports + rumble when ``use_real_adapter=True`` (or virtual pad when
    False), and installs the lag-test ``[OnFrame]`` GameSettings INI files.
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
    write_rsbe01_ini(
        target_user_dir,
        launcher_path=launcher_dol,
        auto_boot=auto_boot,
        suppress_pause=suppress_pause,
    )
    return target_user_dir


@dataclass
class RunOptions:
    """Configuration for executing one end-to-end Project+ lag-test run."""

    dolphin_exe: Path | None = None
    launcher_dol: Path | None = None
    user_dir: Path | None = None
    brawl_iso: Path | None = None
    sd_raw: Path | None = None
    install_kind: str = "brawl_online"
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


def resolve_install(opts: RunOptions) -> DolphinInstall:
    """Merge explicit CLI overrides with auto-detected Brawl Online installation."""
    detected = detect_brawl_online_install() if opts.install_kind == "brawl_online" else None
    return DolphinInstall(
        kind=opts.install_kind,
        dolphin_exe=opts.dolphin_exe or (detected.dolphin_exe if detected else None),
        launcher_dol=opts.launcher_dol or (detected.launcher_dol if detected else None),
        user_dir=opts.user_dir or (detected.user_dir if detected else None),
        brawl_iso=opts.brawl_iso or (detected.brawl_iso if detected else None),
        sd_raw=opts.sd_raw or (detected.sd_raw if detected else None),
        version=detected.version if detected else "",
        launcher_settings_path=detected.launcher_settings_path if detected else None,
    )


def build_report_from_capture(
    capture: AdapterCapture,
    audit: AuditReport | None,
    *,
    target_emulator: str,
    crt_reference_ms: float = PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    crt_reference_label: str = "Est. P+ Wii + CRT (58.2 + 1f)",
    include_online_projections: bool = True,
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
    projections = (
        build_brawl_online_projections(
            primary.average80_ms,
            configured_input_delay=audit.online_input_delay if audit else 0,
            rollback_present_pacing=audit.rollback_present_pacing if audit else True,
            crt_reference_ms=crt_reference_ms,
        )
        if (primary is not None and include_online_projections)
        else []
    )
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
    install = resolve_install(opts)

    # Validate required emulator/game paths BEFORE arming the physical USB adapter!
    if not opts.skip_dolphin_launch and not opts.mock_adapter:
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
            raise FileNotFoundError(
                f"Cannot launch Dolphin - missing required paths: {', '.join(missing)}. "
                "Pass them explicitly via CLI flags or install Brawl Online."
            )

    audit: AuditReport | None = None
    if install.user_dir is not None and install.user_dir.is_dir():
        audit = audit_dolphin_setup(
            install.user_dir,
            install_kind=install.kind,
            dolphin_version=install.version,
            launcher_settings_path=install.launcher_settings_path,
        )

    adapter: AdapterClient = (
        client
        if client is not None
        else (MockAdapterClient() if opts.mock_adapter else LibUsbAdapterClient())
    )

    log("Step 1/4: Connecting to Lossless Adapter (RAM-only lag-test mode, zero flash writes)...")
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
        # Release USB interface so Dolphin can open the GameCube adapter cleanly.
        adapter.close()

    if not opts.skip_dolphin_launch and not opts.mock_adapter:
        assert install.dolphin_exe and install.launcher_dol and install.brawl_iso and install.sd_raw

        log("Step 2/4: Preparing isolated Dolphin User directory (read-only sd.raw)...")
        with tempfile.TemporaryDirectory(prefix="pplus-lag-test-") as td:
            tmp_user = Path(td) / "User"
            prepare_isolated_user_dir(
                install.user_dir,
                tmp_user,
                launcher_dol=install.launcher_dol,
                brawl_iso=install.brawl_iso,
                sd_raw=install.sd_raw,
                use_real_adapter=True,
                auto_boot=opts.auto_boot,
                suppress_pause=opts.suppress_pause,
            )
            cmd = [
                str(install.dolphin_exe),
                "-u",
                str(tmp_user),
                "-b",
                "-e",
                str(install.launcher_dol),
            ]
            log(
                "Step 3/4: Launching Project+ Dolphin.\n"
                "  1. Wait ~5s for the solid white screen, then ~6s for the boot-rumble handshake\n"
                "     and adapter init sequence to finish (screen may toggle black/white during init).\n"
                "  2. Hold the back of the adapter (photodiode hole) against the vertical center of\n"
                "     your display.\n"
                "  3. Press the adapter button ONCE to start flashing (WARNING: screen flashes >10x/s;\n"
                "     look away if photosensitive). Hold steady for 20+ seconds.\n"
                "  4. Press the adapter button AGAIN to stop flashing and save the run.\n"
                "  5. Close Dolphin to collect results and generate your JSON + HTML report."
            )
            proc = subprocess.Popen(cmd)
            try:
                proc.wait()
            except KeyboardInterrupt:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                raise
    else:
        log("Step 2-3/4: Skipping Dolphin launch (mock/dry-run mode).")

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
    target_label = (
        f"Brawl Online Dolphin {install.version}".strip()
        if install.kind == "brawl_online"
        else "Project+ Dolphin"
    )
    extra_notes = ["Mock adapter capture (offline dry-run)."] if opts.mock_adapter else []
    report = build_report_from_capture(
        capture,
        audit,
        target_emulator=target_label,
        crt_reference_ms=opts.crt_reference_ms,
        crt_reference_label=opts.crt_reference_label,
        include_online_projections=(install.kind == "brawl_online"),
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
