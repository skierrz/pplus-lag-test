"""Module entrypoint for ``python -m pplus_lag_test``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
