"""Double-click desktop launcher for the Project+ Lossless Adapter Lag Test GUI (no console window)."""

import argparse
import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if not getattr(sys, "frozen", False) and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _show_error(title: str, message: str) -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        sys.stderr.write(f"{title}: {message}\n")


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--port", type=int, default=0)
        parser.add_argument("--out-dir", default="")
        parser.add_argument("--no-open", action="store_true")
        args, _ = parser.parse_known_args(argv)

        from pplus_lag_test.gui import launch_gui

        if args.out_dir:
            out_dir: Path | None = Path(args.out_dir)
        elif getattr(sys, "frozen", False):
            out_dir = None  # Saves next to ProjectPlusLagTest.exe (or Documents fallback)
        else:
            out_dir = ROOT / "lag-test-results"

        return launch_gui(
            port=args.port,
            output_dir=out_dir,
            open_browser=not args.no_open,
        )
    except Exception:
        _show_error("Project+ Lag Test GUI Error", traceback.format_exc())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
