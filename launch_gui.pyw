"""Double-click desktop launcher for the Project+ Lossless Adapter Lag Test GUI (no console window)."""

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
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


def main() -> int:
    try:
        from pplus_lag_test.gui import launch_gui

        return launch_gui(output_dir=ROOT / "lag-test-results")
    except Exception:
        _show_error("Project+ Lag Test GUI Error", traceback.format_exc())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
