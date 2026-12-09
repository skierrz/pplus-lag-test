"""Command-line interface for the Project+ Lossless Adapter lag test suite.

Subcommands:
  gui              Launch the local desktop GUI workbench.
  audit            Inspect Brawl Online, Brawlback, EmissaryRecomp, or P+ Dolphin configs and monitors.
  run              Run a lag test (auto-switches stock adapter mode or --no-auto-switch / --mock).
  restore-adapter  Switch a Lossless Adapter from Lag Test or Config mode back to Switch/Dolphin mode.
  bench            Run automated software Input-to-Present + frame-pacing benchmarks (no sensor needed).
  analyze          Analyze a saved pplus-lag-test JSON or LAM2 v5 JSON capture into HTML.
  emit-ini         Export the Project+ 3.2.1 [OnFrame] GameSettings INI files for Dolphin.
  emit-gct         Patch a Project+ 3.2.1 RSBE01.gct codeset with the lag-test Gecko codes.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from . import __version__
from .analysis import (
    DEFAULT_CRT_REFERENCE_LABEL,
    MELEE_CRT_REFERENCE_MS,
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    load_capture_json,
    render_html_report,
)
from .bench import (
    BenchConfig,
    PresentTelemetrySummary,
    run_benchmark_matrix,
)
from .config_audit import (
    AuditReport,
    audit_dolphin_setup,
    audit_emissary_setup,
    detect_brawl_online_install,
    detect_brawlback_install,
    detect_emissary_recomp_install,
    resolve_brawlback_metadata,
    resolve_emissary_metadata,
)
from .gui import launch_gui
from .payload import (
    DEFAULT_STAGE_PRESET,
    STAGE_PRESETS,
    parse_gecko_codelist_limit,
    patch_gct_bytes,
    resolve_stage_preset,
    write_rsbe01_ini,
)
from .runner import (
    VALID_ROLLBACK_MODES,
    RunOptions,
    SettingOverrides,
    build_report_from_capture,
    run_lag_test,
)
from .usb_protocol import AdapterProtocolError, LibUsbAdapterClient


def _print_audit(report: AuditReport) -> None:
    print(f"Setup Audit ({report.install_kind} {report.dolphin_version})".strip())
    print(f"User Dir: {report.user_dir}")
    if report.install_kind == "emissary_recomp":
        interp_str = (
            "Off (60 FPS)"
            if report.frame_interpolation_fps <= 0
            else f"{report.frame_interpolation_fps} FPS ({report.frame_interpolation_mode})"
        )
        off_str = (
            f" | OfflineDelay={report.online_offline_input_delay}f"
            if report.online_offline_input_delay > 0
            else ""
        )
        print(
            f"Summary: GFX={report.gfx_backend} | Display={report.display_mode} | "
            f"VSync={report.vsync_mode} | Interp={interp_str} | "
            f"Quality={report.resolution_multiplier:g}x {report.msaa}xMSAA | "
            f"OnlineDelay={report.online_input_delay_label}{off_str}"
        )
    elif report.install_kind == "brawlback":
        res_str = (
            "Auto"
            if report.brawlback_internal_resolution == 0
            else f"{report.brawlback_internal_resolution}x"
        )
        print(
            f"Summary: GFX={report.gfx_backend} | Res={res_str} | "
            f"Audio={report.audio_backend} | VSync={report.vsync} | ImmXFB={report.immediate_xfb} | "
            f"Fullscreen={report.fullscreen} (Borderless={report.borderless_fullscreen}) | "
            f"OnlineLatency={report.online_input_delay_label}"
        )
    else:
        off_str = (
            f" | OfflineDelay={report.online_offline_input_delay}f"
            if report.online_offline_input_delay > 0
            else ""
        )
        print(
            f"Summary: GFX={report.gfx_backend} | Audio={report.audio_backend} | "
            f"VSync={report.vsync} | ImmXFB={report.immediate_xfb} | "
            f"Fullscreen={report.fullscreen} (Borderless={report.borderless_fullscreen}) | "
            f"OnlineDelay={report.online_input_delay_label}{off_str}"
        )
    print("")
    for f in report.findings:
        tag = f"[{f.severity.upper():4s}]"
        print(f"  {tag} {f.category:8s} {f.setting}: {f.actual}")
        if f.severity in ("fail", "warn", "info"):
            print(f"           -> {f.message}")


def _cmd_audit(args: argparse.Namespace) -> int:
    if args.kind == "emissary_recomp":
        explicit_user = Path(args.user_dir) if args.user_dir else None
        explicit_game = Path(args.emissary_game_dir) if args.emissary_game_dir else None
        explicit_online = Path(args.online_user_dir) if args.online_user_dir else None
        user_dir, em_ver, game_dir, online_ud, settings_path = resolve_emissary_metadata(
            explicit_user,
            explicit_game,
            explicit_online,
        )
        if user_dir is None or not user_dir.is_dir():
            print(
                "error: could not locate EmissaryRecomp UserData directory. "
                "Pass --user-dir PATH explicitly.",
                file=sys.stderr,
            )
            return 2
        report = audit_emissary_setup(
            user_dir,
            emissary_version=em_ver,
            emissary_game_dir=game_dir,
            online_user_dir=online_ud,
            launcher_settings_path=settings_path,
        )
    elif args.kind == "brawlback":
        explicit_user = Path(args.user_dir) if args.user_dir else None
        user_dir, bb_ver, settings_path = resolve_brawlback_metadata(explicit_user)
        if user_dir is None or not user_dir.is_dir():
            print(
                "error: could not locate Brawlback Dolphin User directory. "
                "Pass --user-dir PATH explicitly.",
                file=sys.stderr,
            )
            return 2
        report = audit_dolphin_setup(
            user_dir,
            install_kind="brawlback",
            dolphin_version=bb_ver,
            launcher_settings_path=settings_path,
        )
    else:
        install = (
            detect_brawl_online_install()
            if (args.kind == "brawl_online")
            else None
        )
        user_dir = Path(args.user_dir) if args.user_dir else (install.user_dir if install else None)
        if user_dir is None or not user_dir.is_dir():
            print(
                "error: could not locate Dolphin User directory. "
                "Pass --user-dir PATH explicitly.",
                file=sys.stderr,
            )
            return 2
        bo_ver = ""
        bo_settings: Path | None = None
        if args.kind == "brawl_online":
            resolved_u = user_dir.resolve()
            if install is not None and install.user_dir is not None and install.user_dir.resolve() == resolved_u:
                bo_ver = install.version
                bo_settings = install.launcher_settings_path
            elif resolved_u.parent.name.lower() == "netplay" and (resolved_u.parent.parent / "Settings").is_file():
                bo_settings = resolved_u.parent.parent / "Settings"
        report = audit_dolphin_setup(
            user_dir,
            install_kind=args.kind,
            dolphin_version=bo_ver,
            launcher_settings_path=bo_settings,
        )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, allow_nan=False))
    else:
        _print_audit(report)
    has_fail = any(f.severity == "fail" for f in report.findings)
    return 1 if (args.strict and has_fail) else 0


def _cmd_emit_ini(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    written = write_rsbe01_ini(
        out_dir,
        launcher_path=args.launcher_dol,
        stage_preset=args.stage,
        auto_boot=not args.no_auto_boot,
        suppress_pause=not args.no_pause_suppress,
    )
    for p in written:
        print(f"wrote: {p}")
    return 0


def _cmd_emit_gct(args: argparse.Namespace) -> int:
    base_path = Path(args.base_gct)
    out_path = Path(args.out_gct)
    if not base_path.is_file():
        print(f"error: base GCT file not found: {base_path}", file=sys.stderr)
        return 2
    max_bytes = None
    if args.gc_txt:
        gc_txt_path = Path(args.gc_txt)
        if not gc_txt_path.is_file():
            print(f"error: gc.txt not found: {gc_txt_path}", file=sys.stderr)
            return 2
        max_bytes = parse_gecko_codelist_limit(
            gc_txt_path.read_text(encoding="utf-8-sig", errors="replace")
        )
    patched = patch_gct_bytes(
        base_path.read_bytes(),
        stage_preset=args.stage,
        auto_boot=not args.no_auto_boot,
        suppress_pause=not args.no_pause_suppress,
        max_gct_bytes=max_bytes,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(patched)
    print(f"wrote: {out_path} ({len(patched)} bytes, stage={args.stage})")
    return 0


def _cmd_analyze(args: argparse.Namespace) -> int:
    capture_path = Path(args.capture)
    if not capture_path.is_file():
        print(f"error: file not found: {capture_path}", file=sys.stderr)
        return 2
    capture, meta = load_capture_json(capture_path)
    crt_ms = args.crt_reference_ms
    crt_label = args.crt_reference_label
    if args.melee_crt:
        crt_ms = MELEE_CRT_REFERENCE_MS
        crt_label = "Melee Console + CRT + PDF"
    if not math.isfinite(crt_ms) or crt_ms <= 0.0:
        print(f"error: --crt-reference-ms must be a positive finite number, got {crt_ms!r}", file=sys.stderr)
        return 2

    is_lam2 = meta.get("source_format") == "lam2_v5"
    raw_saved = meta.get("raw") if (not is_lam2 and isinstance(meta.get("raw"), dict)) else {}
    saved_target = str(raw_saved.get("target_emulator") or "").strip() if raw_saved else ""
    saved_audit = AuditReport.from_dict(raw_saved.get("audit")) if raw_saved else None

    if args.kind is not None:
        eff_kind = args.kind
    elif saved_audit is not None and saved_audit.install_kind in (
        "brawl_online",
        "brawlback",
        "emissary_recomp",
        "project_plus",
    ):
        eff_kind = saved_audit.install_kind
    elif "brawlback" in saved_target.lower():
        eff_kind = "brawlback"
    elif "emissary" in saved_target.lower():
        eff_kind = "emissary_recomp"
    else:
        eff_kind = "brawl_online"

    audit = None
    if args.user_dir:
        if eff_kind == "emissary_recomp":
            em_u, em_ver, em_game, em_online, em_settings = resolve_emissary_metadata(
                Path(args.user_dir)
            )
            if em_u is not None and em_u.is_dir():
                audit = audit_emissary_setup(
                    em_u,
                    emissary_version=em_ver,
                    emissary_game_dir=em_game,
                    online_user_dir=em_online,
                    launcher_settings_path=em_settings,
                )
        elif eff_kind == "brawlback":
            bb_u, bb_ver, bb_settings = resolve_brawlback_metadata(Path(args.user_dir))
            if bb_u is not None and bb_u.is_dir():
                audit = audit_dolphin_setup(
                    bb_u,
                    install_kind="brawlback",
                    dolphin_version=bb_ver,
                    launcher_settings_path=bb_settings,
                )
        else:
            u_path = Path(args.user_dir)
            bo_settings_a: Path | None = None
            if eff_kind == "brawl_online":
                ru = u_path.resolve()
                if ru.parent.name.lower() == "netplay" and (ru.parent.parent / "Settings").is_file():
                    bo_settings_a = ru.parent.parent / "Settings"
            audit = audit_dolphin_setup(
                u_path,
                install_kind=eff_kind,
                launcher_settings_path=bo_settings_a,
            )
    elif saved_audit is not None and (args.kind is None or saved_audit.install_kind == args.kind):
        audit = saved_audit

    if is_lam2:
        target_label = "Imported LAM2 Capture"
    elif args.kind is not None and (
        not saved_target or (saved_audit is not None and saved_audit.install_kind != args.kind)
    ):
        if args.kind == "emissary_recomp":
            target_label = "EmissaryRecomp"
        elif args.kind == "brawlback":
            target_label = "Brawlback Dolphin"
        elif args.kind == "brawl_online":
            target_label = "Brawl Online Dolphin"
        else:
            target_label = "Project+ Dolphin"
    elif saved_target:
        target_label = saved_target
    elif eff_kind == "emissary_recomp":
        target_label = "EmissaryRecomp"
    elif eff_kind == "brawlback":
        target_label = "Brawlback Dolphin"
    else:
        target_label = "Project+ Dolphin"

    saved_pt = PresentTelemetrySummary.from_dict(raw_saved.get("present_telemetry")) if raw_saved else None
    saved_overrides = raw_saved.get("overrides_applied") if isinstance(raw_saved.get("overrides_applied"), dict) else None
    saved_rb = raw_saved.get("rollback_session") if isinstance(raw_saved.get("rollback_session"), dict) else None
    is_lam2_saved = is_lam2 or saved_target.startswith("Imported LAM2")
    saved_eng_frames: int | None = 0 if is_lam2_saved else None

    report = build_report_from_capture(
        capture,
        audit,
        target_emulator=target_label,
        install_kind=(None if is_lam2_saved else eff_kind),
        crt_reference_ms=crt_ms,
        crt_reference_label=crt_label,
        include_online_projections=(
            eff_kind in ("brawl_online", "brawlback", "emissary_recomp") and not is_lam2
        ),
        present_telemetry=saved_pt,
        overrides_applied=saved_overrides,
        rollback_session=saved_rb,
        engine_pipeline_frames=saved_eng_frames,
    )

    if report.run_analyses:
        p = report.run_analyses[report.primary_run_index]
        print(f"Analyzed {len(report.run_analyses)} run(s) from {capture_path.name}:")
        print(
            f"  Primary run #{report.primary_run_index}: avg80={p.average80_ms:.2f} ms, "
            f"median={p.median_ms:.2f} ms, resp(0->80%)={p.response_0_80_ms:.2f} ms, "
            f"n={p.nb_measures} (outliers={p.outliers_excluded}), poll={p.polling_rate_hz:.1f} Hz"
        )
        if report.setup_grade is not None:
            g = report.setup_grade
            print(
                f"  Grade: {g.grade} ({g.summary}) | Recommended CRT delay: {g.recommended_crt_delay_frames}f "
                f"({g.projected_at_recommended_delay_ms:.1f} ms, {g.delta_at_recommended_delay_ms:+.1f} ms vs CRT)"
            )
        print(
            f"  Quantiles: 1%={p.quantile1_ms:.2f} | 10%={p.quantile10_ms:.2f} | "
            f"50%={p.median_ms:.2f} | 90%={p.quantile90_ms:.2f} | 99%={p.quantile99_ms:.2f} ms"
        )
    if args.html:
        html_path = Path(args.html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html_report(report), encoding="utf-8")
        print(f"wrote HTML report: {html_path}")
    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report.to_dict(), indent=2, allow_nan=False), encoding="utf-8")
        print(f"wrote JSON summary: {json_path}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    crt_ms = MELEE_CRT_REFERENCE_MS if args.melee_crt else args.crt_reference_ms
    crt_label = "Melee Console + CRT + PDF" if args.melee_crt else args.crt_reference_label
    if not math.isfinite(crt_ms) or crt_ms <= 0.0:
        print(f"error: --crt-reference-ms must be a positive finite number, got {crt_ms!r}", file=sys.stderr)
        return 2
    raw_ov: dict[str, object] = {}
    if args.gfx_backend:
        raw_ov["gfx_backend"] = args.gfx_backend
    if args.display_mode:
        raw_ov["display_mode"] = args.display_mode
    if args.vsync:
        if args.kind == "emissary_recomp":
            raw_ov["vsync_mode"] = args.vsync
        elif args.vsync in ("on", "off"):
            raw_ov["vsync"] = args.vsync == "on"
        else:
            print(
                f"error: --vsync {args.vsync!r} is only valid for emissary_recomp; use on or off for Dolphin.",
                file=sys.stderr,
            )
            return 2
    if args.internal_resolution is not None:
        raw_ov["internal_resolution"] = args.internal_resolution
    if args.immediate_xfb:
        raw_ov["immediate_xfb"] = args.immediate_xfb == "on"
    if args.early_xfb:
        raw_ov["early_xfb"] = args.early_xfb == "on"
    if args.rush_present:
        raw_ov["rush_frame_presentation"] = args.rush_present == "on"
    if args.smooth_early:
        raw_ov["smooth_early_presentation"] = args.smooth_early == "on"
    if args.rollback_pacing:
        raw_ov["rollback_present_pacing"] = args.rollback_pacing == "on"
    if args.audio_backend:
        raw_ov["audio_backend"] = args.audio_backend
    if args.interp_fps is not None:
        raw_ov["frame_interpolation_fps"] = args.interp_fps
    if args.interp_mode:
        raw_ov["frame_interpolation_mode"] = args.interp_mode
    if args.res_mult is not None:
        raw_ov["resolution_multiplier"] = args.res_mult
    if args.msaa is not None:
        raw_ov["msaa"] = args.msaa
    try:
        overrides = SettingOverrides.from_dict(raw_ov, install_kind=args.kind) if raw_ov else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    opts = RunOptions(
        dolphin_exe=Path(args.dolphin) if args.dolphin else None,
        launcher_dol=Path(args.launcher_dol) if args.launcher_dol else None,
        user_dir=Path(args.user_dir) if args.user_dir else None,
        brawl_iso=Path(args.brawl_iso) if args.brawl_iso else None,
        sd_raw=Path(args.sd_raw) if args.sd_raw else None,
        emissary_game_dir=Path(args.emissary_game_dir) if args.emissary_game_dir else None,
        online_user_dir=Path(args.online_user_dir) if args.online_user_dir else None,
        install_kind=args.kind,
        stage_preset=args.stage,
        output_dir=Path(args.out_dir),
        crt_reference_ms=crt_ms,
        crt_reference_label=crt_label,
        await_button_press=args.await_button_after_match,
        use_variance_reduction=not args.no_variance_reduction,
        auto_boot=not args.no_auto_boot,
        auto_switch_mode=not args.no_auto_switch,
        mock_adapter=args.mock,
        skip_dolphin_launch=args.mock,
        enable_presentmon=not args.no_presentmon,
        presentmon_exe=Path(args.presentmon) if args.presentmon else None,
        overrides=overrides,
        rollback_mode=args.rollback_mode,
        rollback_delay_frames=args.rollback_delay,
        rollback_window=args.rollback_window,
        rollback_stress=args.rollback_stress,
    )
    try:
        report, _, _ = run_lag_test(opts)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except AdapterProtocolError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if report.run_analyses:
        p = report.run_analyses[report.primary_run_index]
        grade_str = f" | Grade {report.setup_grade.grade}" if report.setup_grade else ""
        print(
            f"\nResult: avg80 = {p.average80_ms:.2f} ms{grade_str} | median = {p.median_ms:.2f} ms | "
            f"0->80% resp = {p.response_0_80_ms:.2f} ms | n = {p.nb_measures}"
        )
        if report.setup_grade is not None:
            g = report.setup_grade
            print(
                f"CRT Parity: Recommended delay {g.recommended_crt_delay_frames}f "
                f"({g.projected_at_recommended_delay_ms:.1f} ms, {g.delta_at_recommended_delay_ms:+.1f} ms vs CRT)"
            )
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    valid_targets = ("brawl_online", "emissary_recomp", "brawlback", "project_plus")
    if args.targets.strip():
        targets: list[str] = []
        for raw_t in args.targets.split(","):
            t = raw_t.strip()
            if t and t not in targets:
                targets.append(t)
    else:
        targets = []
        if detect_brawl_online_install() is not None:
            targets.append("brawl_online")
        if detect_emissary_recomp_install() is not None:
            targets.append("emissary_recomp")
        if detect_brawlback_install() is not None:
            targets.append("brawlback")
        if not targets:
            targets = ["brawl_online"] if args.mock else []
    if not targets:
        print(
            "error: no installed Project+ targets auto-detected. Pass --targets explicitly "
            "(e.g. --targets brawl_online,emissary_recomp,brawlback).",
            file=sys.stderr,
        )
        return 2
    for t in targets:
        if t not in valid_targets:
            print(f"error: unknown target {t!r}; choose from {', '.join(valid_targets)}", file=sys.stderr)
            return 2

    raw_stages = [s.strip() for s in args.stages.split(",") if s.strip()] or [DEFAULT_STAGE_PRESET]
    stages: list[str] = []
    for s in raw_stages:
        try:
            k = resolve_stage_preset(s).key
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if k not in stages:
            stages.append(k)

    if args.display_mode == "exclusive" and not args.pacing_only:
        print(
            "error: --display-mode exclusive requires --pacing-only (DXGI Desktop Duplication cannot sample "
            "pixels in Exclusive Fullscreen; use borderless or windowed for virtual-photodiode runs).",
            file=sys.stderr,
        )
        return 2

    if not math.isfinite(args.duration) or args.duration <= 0.0:
        print("error: --duration must be a finite positive number.", file=sys.stderr)
        return 2

    backends = [b.strip() for b in args.backends.split(",") if b.strip()] if args.backends.strip() else [""]
    flashes = max(5, min(500, int(args.flashes)))
    duration_s = max(2.0, min(300.0, float(args.duration)))
    pm_exe = Path(args.presentmon) if args.presentmon else None

    configs: list[BenchConfig] = []
    for t in targets:
        for st in stages:
            for bk in backends:
                configs.append(
                    BenchConfig(
                        install_kind=t,
                        stage_preset=st,
                        display_mode=args.display_mode,
                        gfx_backend=bk,
                        num_flashes=flashes,
                        pacing_only=args.pacing_only,
                        pacing_duration_s=duration_s,
                        presentmon_exe=pm_exe,
                        mock=args.mock,
                        dolphin_exe=Path(args.dolphin) if args.dolphin else None,
                        launcher_dol=Path(args.launcher_dol) if args.launcher_dol else None,
                        user_dir=Path(args.user_dir) if args.user_dir else None,
                        brawl_iso=Path(args.brawl_iso) if args.brawl_iso else None,
                        sd_raw=Path(args.sd_raw) if args.sd_raw else None,
                        emissary_game_dir=Path(args.emissary_game_dir) if args.emissary_game_dir else None,
                        online_user_dir=Path(args.online_user_dir) if args.online_user_dir else None,
                    )
                )

    suite, _, _ = run_benchmark_matrix(configs, output_dir=Path(args.out_dir))
    print("\nSummary:")
    for e in suite.entries:
        if e.error:
            print(f"  {e.target_label:28s} | {e.stage_preset:20s} | ERROR: {e.error}")
            continue
        lat_s = (
            f"in->present={e.latency.avg_ms:.2f} ms (med {e.latency.median_ms:.2f}, n={e.latency.samples})"
            if (e.latency and e.latency.samples > 0)
            else "pacing-only"
        )
        pacing = e.presentmon or e.dxgi_pacing
        fps_s = (
            f"{pacing.avg_fps:.1f} FPS (1% low {pacing.fps_1pct_low:.1f}, p99 {pacing.frame_time_p99_ms:.2f} ms)"
            if pacing
            else "no pacing"
        )
        print(f"  {e.target_label:28s} | {e.stage_preset:20s} | {lat_s} | {fps_s}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    stage_choices = tuple(STAGE_PRESETS.keys())
    kind_choices = ("brawl_online", "brawlback", "emissary_recomp", "project_plus")

    p = argparse.ArgumentParser(
        prog="pplus-lag-test",
        description="Project+ Lossless Adapter lag test suite (Brawl Online, Brawlback, EmissaryRecomp & P+ Dolphin).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_audit = sub.add_parser("audit", help="Audit Brawl Online, Brawlback, EmissaryRecomp, or Dolphin configs and monitors")
    s_audit.add_argument("--user-dir", default="", help="Dolphin User or EmissaryRecomp UserData directory")
    s_audit.add_argument("--emissary-game-dir", default="", help="Optional Brawl .iso disc image or extracted game/DATA path (EmissaryRecomp)")
    s_audit.add_argument("--online-user-dir", default="", help="Optional Brawl Online netplay/User path for online delay audit")
    s_audit.add_argument("--kind", choices=kind_choices, default="brawl_online")
    s_audit.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    s_audit.add_argument("--strict", action="store_true", help="Exit non-zero if any FAIL findings exist")

    s_emit = sub.add_parser("emit-ini", help="Write lag-test [OnFrame] GameSettings INIs for Dolphin")
    s_emit.add_argument("out_dir", help="Dolphin User directory (writes into <out_dir>/GameSettings/)")
    s_emit.add_argument("--launcher-dol", default="Project+ Offline Launcher.dol")
    s_emit.add_argument("--stage", choices=stage_choices, default=DEFAULT_STAGE_PRESET)
    s_emit.add_argument("--no-auto-boot", action="store_true")
    s_emit.add_argument("--no-pause-suppress", action="store_true")

    s_gct = sub.add_parser("emit-gct", help="Patch a Project+ RSBE01.gct codeset with the lag-test Gecko codes")
    s_gct.add_argument("base_gct", help="Input Project+ 3.2.1 RSBE01.gct (read-only)")
    s_gct.add_argument("out_gct", help="Output patched RSBE01.gct path")
    s_gct.add_argument("--gc-txt", default="", help="Optional gc.txt to validate codelist byte capacity")
    s_gct.add_argument("--stage", choices=stage_choices, default=DEFAULT_STAGE_PRESET)
    s_gct.add_argument("--no-auto-boot", action="store_true")
    s_gct.add_argument("--no-pause-suppress", action="store_true")

    s_an = sub.add_parser("analyze", help="Analyze a saved JSON capture and generate an HTML report")
    s_an.add_argument("capture", help="Path to pplus-lag-test JSON or LAM2 v5 JSON file")
    s_an.add_argument("--html", default="", help="Output path for standalone HTML report")
    s_an.add_argument("--json-out", default="", help="Output path for analyzed JSON")
    s_an.add_argument("--user-dir", default="", help="Optional Dolphin User or EmissaryRecomp UserData directory")
    s_an.add_argument(
        "--kind",
        choices=kind_choices,
        default=None,
        help="Override target emulator kind (default: infer from saved JSON)",
    )
    s_an.add_argument("--crt-reference-ms", type=float, default=PPLUS_CRT_REFERENCE_ESTIMATE_MS)
    s_an.add_argument("--crt-reference-label", default=DEFAULT_CRT_REFERENCE_LABEL)
    s_an.add_argument("--melee-crt", action="store_true", help="Compare against Console + CRT 58.2 ms")

    s_run = sub.add_parser("run", help="Run an end-to-end lag test with the Lossless Adapter")
    s_run.add_argument("--dolphin", default="", help="Path to Dolphin or EmissaryRecomp (WiiCompiled.exe) executable")
    s_run.add_argument("--launcher-dol", default="", help="Path to Project+ Launcher .dol (Dolphin)")
    s_run.add_argument("--user-dir", default="", help="Path to Dolphin User or EmissaryRecomp UserData directory")
    s_run.add_argument("--brawl-iso", default="", help="Path to Super Smash Bros. Brawl NTSC-U ISO (Dolphin)")
    s_run.add_argument("--emissary-game-dir", default="", help="Path to Brawl .iso disc image or extracted game/DATA folder (EmissaryRecomp)")
    s_run.add_argument("--online-user-dir", default="", help="Optional Brawl Online netplay/User folder (EmissaryRecomp)")
    s_run.add_argument("--sd-raw", default="", help="Path to Project+ sd.raw image")
    s_run.add_argument("--kind", choices=kind_choices, default="brawl_online")
    s_run.add_argument(
        "--stage",
        choices=stage_choices,
        default=DEFAULT_STAGE_PRESET,
        help=f"Stage preset for auto-boot (default: {DEFAULT_STAGE_PRESET})",
    )
    s_run.add_argument("--out-dir", default="lag-test-results", help="Directory for JSON + HTML reports")
    s_run.add_argument("--crt-reference-ms", type=float, default=PPLUS_CRT_REFERENCE_ESTIMATE_MS)
    s_run.add_argument("--crt-reference-label", default=DEFAULT_CRT_REFERENCE_LABEL)
    s_run.add_argument("--melee-crt", action="store_true")
    s_run.add_argument(
        "--await-button-after-match",
        action="store_true",
        help="Set awaitButtonPressAfterMatchStart=1 in adapter runtime config",
    )
    s_run.add_argument("--no-variance-reduction", action="store_true")
    s_run.add_argument(
        "--no-auto-boot",
        action="store_true",
        help="Skip CSS/SSS auto-boot hooks so you can navigate manually to a match",
    )
    s_run.add_argument(
        "--no-auto-switch",
        action="store_true",
        help="Do not automatically switch the Lossless Adapter between Switch/Dolphin and Slippi Lag Test modes (strict zero-write RAM-only mode)",
    )
    s_run.add_argument("--presentmon", default="", help="Optional path to Intel PresentMon CLI for ETW telemetry")
    s_run.add_argument("--no-presentmon", action="store_true", help="Disable optional PresentMon ETW sidecar")
    s_run.add_argument(
        "--rollback-mode",
        choices=VALID_ROLLBACK_MODES,
        default="offline",
        help="Test mode: offline (0f baseline) or active_rollback (real Brawl Online / Brawlback rollback hooks)",
    )
    s_run.add_argument(
        "--rollback-delay",
        type=int,
        default=2,
        help="Local input delay frames (0..10) when --rollback-mode active_rollback (default: 2)",
    )
    s_run.add_argument(
        "--rollback-window",
        type=int,
        default=5,
        help="Brawlback rollback window frames (1..10) when --rollback-mode active_rollback (default: 5)",
    )
    s_run.add_argument(
        "--rollback-stress",
        action="store_true",
        help="Enable Brawlback native stress rollbacks during active_rollback testing",
    )
    s_run.add_argument("--gfx-backend", default="", help="Isolated per-run graphics backend override (Vulkan, D3D, D3D12, OGL / vulkan, d3d12, auto)")
    s_run.add_argument("--display-mode", choices=("exclusive", "borderless", "windowed"), default="", help="Isolated per-run display mode override")
    s_run.add_argument("--vsync", choices=("on", "off", "auto", "mailbox"), default="", help="Isolated per-run VSync override")
    s_run.add_argument("--internal-resolution", type=int, default=None, help="Isolated per-run Dolphin internal resolution override (0=Auto, 1..12)")
    s_run.add_argument("--immediate-xfb", choices=("on", "off"), default="", help="Isolated per-run ImmediateXFBEnable override (Dolphin)")
    s_run.add_argument("--early-xfb", choices=("on", "off"), default="", help="Isolated per-run EarlyXFBOutput override (Dolphin)")
    s_run.add_argument("--rush-present", choices=("on", "off"), default="", help="Isolated per-run RushFramePresentation override (Brawl Online)")
    s_run.add_argument("--smooth-early", choices=("on", "off"), default="", help="Isolated per-run SmoothEarlyPresentation override (Brawl Online)")
    s_run.add_argument("--rollback-pacing", choices=("on", "off"), default="", help="Isolated per-run RollbackPresentPacing override (Brawl Online)")
    s_run.add_argument("--audio-backend", default="", help="Isolated per-run Dolphin audio backend override (WASAPI, Cubeb)")
    s_run.add_argument("--interp-fps", type=int, default=None, help="Isolated per-run EmissaryRecomp frame_interpolation_fps override (0, 60, 120, 144, 180, 240)")
    s_run.add_argument("--interp-mode", choices=("predict", "interpolate"), default="", help="Isolated per-run EmissaryRecomp frame_interpolation_mode override")
    s_run.add_argument("--res-mult", type=float, default=None, help="Isolated per-run EmissaryRecomp resolution_multiplier override (0.5..4.0)")
    s_run.add_argument("--msaa", type=int, default=None, help="Isolated per-run EmissaryRecomp MSAA override (1, 2, 4, 8)")
    s_run.add_argument("--mock", action="store_true", help="Offline dry-run with synthetic adapter data (never opens USB)")

    s_bench = sub.add_parser(
        "bench",
        help="Run automated software Input-to-Present + frame-pacing benchmarks (no photodiode sensor)",
    )
    s_bench.add_argument(
        "--targets",
        default="",
        help="Comma-separated targets from brawl_online,emissary_recomp,brawlback,project_plus (default: all auto-detected)",
    )
    s_bench.add_argument(
        "--stages",
        default=DEFAULT_STAGE_PRESET,
        help=f"Comma-separated stage presets (default: {DEFAULT_STAGE_PRESET})",
    )
    s_bench.add_argument(
        "--backends",
        default="",
        help="Optional comma-separated graphics backends to sweep (Dolphin: Vulkan,D3D; Emissary: vulkan,d3d12,auto)",
    )
    s_bench.add_argument(
        "--display-mode",
        choices=("borderless", "windowed", "exclusive", "inherit"),
        default="borderless",
        help="Display presentation mode (default: borderless / Independent Flip; exclusive requires --pacing-only)",
    )
    s_bench.add_argument("--flashes", type=int, default=80, help="Black -> White virtual flashes per config (default: 80)")
    s_bench.add_argument(
        "--pacing-only",
        action="store_true",
        help="Skip virtual input flashing; measure steady-state frame pacing + PresentMon only",
    )
    s_bench.add_argument("--duration", type=float, default=15.0, help="Steady-state seconds for --pacing-only (default: 15)")
    s_bench.add_argument("--presentmon", default="", help="Optional path to Intel PresentMon CLI executable")
    s_bench.add_argument("--out-dir", default="lag-test-results", help="Output directory for bench JSON + comparison HTML")
    s_bench.add_argument("--dolphin", default="", help="Optional explicit executable override (single-target bench)")
    s_bench.add_argument("--launcher-dol", default="", help="Optional explicit Launcher .dol override")
    s_bench.add_argument("--user-dir", default="", help="Optional explicit User / UserData dir override")
    s_bench.add_argument("--brawl-iso", default="", help="Optional explicit Brawl ISO override")
    s_bench.add_argument("--sd-raw", default="", help="Optional explicit sd.raw override")
    s_bench.add_argument("--emissary-game-dir", default="", help="Optional explicit Brawl .iso or game/DATA override")
    s_bench.add_argument("--online-user-dir", default="", help="Optional explicit Brawl Online User dir override")
    s_bench.add_argument("--mock", action="store_true", help="Offline synthetic benchmark matrix preview (never launches emulators)")

    s_gui = sub.add_parser("gui", help="Launch the desktop graphical frontend")
    s_gui.add_argument("--port", type=int, default=0, help="Localhost port (default: auto)")
    s_gui.add_argument(
        "--out-dir",
        default="",
        help="Directory for JSON + HTML reports (default: ./lag-test-results or ~/Documents/pplus-lag-test-results)",
    )
    s_gui.add_argument("--no-open", action="store_true", help="Start local server without opening an app window")

    sub.add_parser(
        "restore-adapter",
        help="Switch a Lossless Adapter in Slippi Lag Test or Configuration mode back to Switch/Dolphin mode",
    )

    return p


def _cmd_restore_adapter() -> int:
    client = LibUsbAdapterClient()
    try:
        res = client.switch_to_dolphin_mode(log=print)
    except AdapterProtocolError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(res.get("message", "Restored."))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "audit":
        return _cmd_audit(args)
    if args.cmd == "emit-ini":
        return _cmd_emit_ini(args)
    if args.cmd == "emit-gct":
        return _cmd_emit_gct(args)
    if args.cmd == "analyze":
        return _cmd_analyze(args)
    if args.cmd == "run":
        return _cmd_run(args)
    if args.cmd == "bench":
        return _cmd_bench(args)
    if args.cmd == "restore-adapter":
        return _cmd_restore_adapter()
    if args.cmd == "gui":
        return launch_gui(
            port=args.port,
            output_dir=Path(args.out_dir) if args.out_dir else None,
            open_browser=not args.no_open,
        )
    return 2


if __name__ == "__main__":
    sys.exit(main())
