"""Command-line interface for the Project+ Lossless Adapter lag test suite.

Subcommands:
  gui       Launch the local desktop GUI workbench.
  audit     Inspect Brawl Online, Brawlback, EmissaryRecomp, or P+ Dolphin configs and monitors.
  run       Run a lag test (real RAM-only USB adapter or --mock offline dry-run).
  analyze   Analyze a saved pplus-lag-test JSON or LAM2 v5 JSON capture into HTML.
  emit-ini  Export the Project+ 3.2.1 [OnFrame] GameSettings INI files for Dolphin.
  emit-gct  Patch a Project+ 3.2.1 RSBE01.gct codeset with the lag-test Gecko codes.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from . import __version__
from .analysis import (
    MELEE_CRT_REFERENCE_MS,
    PPLUS_CRT_REFERENCE_ESTIMATE_MS,
    load_capture_json,
    render_html_report,
)
from .config_audit import (
    AuditReport,
    audit_dolphin_setup,
    audit_emissary_setup,
    detect_brawl_online_install,
    resolve_brawlback_metadata,
    resolve_emissary_metadata,
)
from .gui import launch_gui
from .payload import (
    DEFAULT_STAGE_PRESET,
    STAGE_PRESETS,
    parse_gecko_codelist_limit,
    patch_gct_bytes,
    write_rsbe01_ini,
)
from .runner import RunOptions, build_report_from_capture, run_lag_test


def _print_audit(report: AuditReport) -> None:
    print(f"Setup Audit ({report.install_kind} {report.dolphin_version})".strip())
    print(f"User Dir: {report.user_dir}")
    if report.install_kind == "emissary_recomp":
        interp_str = (
            "Off (60 FPS)"
            if report.frame_interpolation_fps <= 0
            else f"{report.frame_interpolation_fps} FPS ({report.frame_interpolation_mode})"
        )
        print(
            f"Summary: GFX={report.gfx_backend} | Display={report.display_mode} | "
            f"VSync={report.vsync_mode} | Interp={interp_str} | "
            f"Quality={report.resolution_multiplier:g}x {report.msaa}xMSAA | "
            f"OnlineDelay={report.online_input_delay_label}"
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
        print(
            f"Summary: GFX={report.gfx_backend} | Audio={report.audio_backend} | "
            f"VSync={report.vsync} | ImmXFB={report.immediate_xfb} | "
            f"Fullscreen={report.fullscreen} (Borderless={report.borderless_fullscreen}) | "
            f"OnlineDelay={report.online_input_delay_label}"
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
            if (not args.user_dir and args.kind == "brawl_online")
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
        report = audit_dolphin_setup(
            user_dir,
            install_kind=args.kind,
            dolphin_version=install.version if install else "",
            launcher_settings_path=install.launcher_settings_path if install else None,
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
            audit = audit_emissary_setup(Path(args.user_dir))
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
            audit = audit_dolphin_setup(Path(args.user_dir), install_kind=eff_kind)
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

    report = build_report_from_capture(
        capture,
        audit,
        target_emulator=target_label,
        install_kind=eff_kind,
        crt_reference_ms=crt_ms,
        crt_reference_label=crt_label,
        include_online_projections=(
            eff_kind in ("brawl_online", "brawlback", "emissary_recomp") and not is_lam2
        ),
    )

    if report.run_analyses:
        p = report.run_analyses[report.primary_run_index]
        print(f"Analyzed {len(report.run_analyses)} run(s) from {capture_path.name}:")
        print(
            f"  Primary run #{report.primary_run_index}: avg80={p.average80_ms:.2f} ms, "
            f"median={p.median_ms:.2f} ms, resp(0->80%)={p.response_0_80_ms:.2f} ms, "
            f"n={p.nb_measures} (outliers={p.outliers_excluded}), poll={p.polling_rate_hz:.1f} Hz"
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
        mock_adapter=args.mock,
        skip_dolphin_launch=args.mock,
    )
    report, _, _ = run_lag_test(opts)
    if report.run_analyses:
        p = report.run_analyses[report.primary_run_index]
        print(
            f"\nResult: avg80 = {p.average80_ms:.2f} ms | median = {p.median_ms:.2f} ms | "
            f"0->80% resp = {p.response_0_80_ms:.2f} ms | n = {p.nb_measures}"
        )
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
    s_audit.add_argument("--emissary-game-dir", default="", help="Optional extracted Brawl game/DATA path (EmissaryRecomp)")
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
    s_an.add_argument("--crt-reference-label", default="Est. P+ Wii + CRT (58.2 + 1f)")
    s_an.add_argument("--melee-crt", action="store_true", help="Compare against Melee CRT 58.2 ms")

    s_run = sub.add_parser("run", help="Run an end-to-end lag test with the Lossless Adapter")
    s_run.add_argument("--dolphin", default="", help="Path to Dolphin or EmissaryRecomp (WiiCompiled.exe) executable")
    s_run.add_argument("--launcher-dol", default="", help="Path to Project+ Launcher .dol (Dolphin)")
    s_run.add_argument("--user-dir", default="", help="Path to Dolphin User or EmissaryRecomp UserData directory")
    s_run.add_argument("--brawl-iso", default="", help="Path to Super Smash Bros. Brawl NTSC-U ISO (Dolphin)")
    s_run.add_argument("--emissary-game-dir", default="", help="Path to extracted Brawl game/DATA folder (EmissaryRecomp)")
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
    s_run.add_argument("--crt-reference-label", default="Est. P+ Wii + CRT (58.2 + 1f)")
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
    s_run.add_argument("--mock", action="store_true", help="Offline dry-run with synthetic adapter data (never opens USB)")

    s_gui = sub.add_parser("gui", help="Launch the desktop graphical frontend")
    s_gui.add_argument("--port", type=int, default=0, help="Localhost port (default: auto)")
    s_gui.add_argument(
        "--out-dir",
        default="",
        help="Directory for JSON + HTML reports (default: ./lag-test-results or ~/Documents/pplus-lag-test-results)",
    )
    s_gui.add_argument("--no-open", action="store_true", help="Start local server without opening an app window")

    return p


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
    if args.cmd == "gui":
        return launch_gui(
            port=args.port,
            output_dir=Path(args.out_dir) if args.out_dir else None,
            open_browser=not args.no_open,
        )
    return 2


if __name__ == "__main__":
    sys.exit(main())
