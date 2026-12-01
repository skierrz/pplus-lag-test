"""Command-line interface for the Project+ Lossless Adapter lag test suite.

Subcommands:
  gui       Launch the local desktop GUI workbench.
  audit     Inspect Brawl Online / Project+ Dolphin configs and monitor refresh rates.
  run       Run a lag test (real RAM-only USB adapter or --mock offline dry-run).
  analyze   Analyze a saved pplus-lag-test JSON or LAM2 v5 JSON capture into HTML.
  emit-ini  Export the Project+ 3.2.1 [OnFrame] GameSettings INI files.
"""

from __future__ import annotations

import argparse
import json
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
    detect_brawl_online_install,
)
from .payload import write_rsbe01_ini
from .gui import launch_gui
from .runner import RunOptions, build_report_from_capture, run_lag_test


def _print_audit(report: AuditReport) -> None:
    print(f"Setup Audit ({report.install_kind} {report.dolphin_version})".strip())
    print(f"User Dir: {report.user_dir}")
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
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_audit(report)
    has_fail = any(f.severity == "fail" for f in report.findings)
    return 1 if (args.strict and has_fail) else 0


def _cmd_emit_ini(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    written = write_rsbe01_ini(
        out_dir,
        launcher_path=args.launcher_dol,
        auto_boot=not args.no_auto_boot,
        suppress_pause=not args.no_pause_suppress,
    )
    for p in written:
        print(f"wrote: {p}")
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

    audit = None
    if args.user_dir:
        audit = audit_dolphin_setup(Path(args.user_dir), install_kind=args.kind)

    is_lam2 = meta.get("source_format") == "lam2_v5"
    target_label = "Imported LAM2 Capture" if is_lam2 else "Project+ Dolphin"
    report = build_report_from_capture(
        capture,
        audit,
        target_emulator=target_label,
        crt_reference_ms=crt_ms,
        crt_reference_label=crt_label,
        include_online_projections=(args.kind == "brawl_online" and not is_lam2),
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
        json_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        print(f"wrote JSON summary: {json_path}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    crt_ms = MELEE_CRT_REFERENCE_MS if args.melee_crt else args.crt_reference_ms
    crt_label = "Melee Console + CRT + PDF" if args.melee_crt else args.crt_reference_label
    opts = RunOptions(
        dolphin_exe=Path(args.dolphin) if args.dolphin else None,
        launcher_dol=Path(args.launcher_dol) if args.launcher_dol else None,
        user_dir=Path(args.user_dir) if args.user_dir else None,
        brawl_iso=Path(args.brawl_iso) if args.brawl_iso else None,
        sd_raw=Path(args.sd_raw) if args.sd_raw else None,
        install_kind=args.kind,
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
    p = argparse.ArgumentParser(
        prog="pplus-lag-test",
        description="Project+ Lossless Adapter lag test suite (Brawl Online & regular P+ Dolphin).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_audit = sub.add_parser("audit", help="Audit Dolphin settings and monitor refresh rates")
    s_audit.add_argument("--user-dir", default="", help="Dolphin User directory (auto-detects Brawl Online if omitted)")
    s_audit.add_argument("--kind", choices=("brawl_online", "project_plus"), default="brawl_online")
    s_audit.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    s_audit.add_argument("--strict", action="store_true", help="Exit non-zero if any FAIL findings exist")

    s_emit = sub.add_parser("emit-ini", help="Write lag-test [OnFrame] GameSettings INIs")
    s_emit.add_argument("out_dir", help="Dolphin User directory (writes into <out_dir>/GameSettings/)")
    s_emit.add_argument("--launcher-dol", default="Project+ Offline Launcher.dol")
    s_emit.add_argument("--no-auto-boot", action="store_true")
    s_emit.add_argument("--no-pause-suppress", action="store_true")

    s_an = sub.add_parser("analyze", help="Analyze a saved JSON capture and generate an HTML report")
    s_an.add_argument("capture", help="Path to pplus-lag-test JSON or LAM2 v5 JSON file")
    s_an.add_argument("--html", default="", help="Output path for standalone HTML report")
    s_an.add_argument("--json-out", default="", help="Output path for analyzed JSON")
    s_an.add_argument("--user-dir", default="", help="Optional Dolphin User directory to include setup audit")
    s_an.add_argument("--kind", choices=("brawl_online", "project_plus"), default="brawl_online")
    s_an.add_argument("--crt-reference-ms", type=float, default=PPLUS_CRT_REFERENCE_ESTIMATE_MS)
    s_an.add_argument("--crt-reference-label", default="Est. P+ Wii + CRT (58.2 + 1f)")
    s_an.add_argument("--melee-crt", action="store_true", help="Compare against Melee CRT 58.2 ms")

    s_run = sub.add_parser("run", help="Run an end-to-end lag test with the Lossless Adapter")
    s_run.add_argument("--dolphin", default="", help="Path to Dolphin executable")
    s_run.add_argument("--launcher-dol", default="", help="Path to Project+ Launcher .dol")
    s_run.add_argument("--user-dir", default="", help="Path to Dolphin User directory")
    s_run.add_argument("--brawl-iso", default="", help="Path to Super Smash Bros. Brawl NTSC-U ISO")
    s_run.add_argument("--sd-raw", default="", help="Path to Project+ sd.raw image")
    s_run.add_argument("--kind", choices=("brawl_online", "project_plus"), default="brawl_online")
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
