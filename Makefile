-include local.mk

PYTHON ?= python3

.PHONY: help gui exe check-host boot-check verify-payload audit bench run

help:
	@echo "Targets:"
	@echo "  make gui              Launch the local desktop GUI app"
	@echo "  make exe              Build standalone Windows dist/ProjectPlusLagTest.exe (PyInstaller)"
	@echo "  make check-host       Run host-side unit tests (no emulator or USB required)"
	@echo "  make verify-payload   Live D3D Dolphin verification of the P+ 3.2.1 lag-test payload"
	@echo "  make audit            Audit local Brawl Online / Brawlback / EmissaryRecomp / Dolphin settings and displays"
	@echo "  make bench            Run a mock dry-run of the automated software benchmark matrix"
	@echo "  make boot-check       Boot isolated P+ Dolphin to Training CSS via harness"
	@echo "  make run              Launch isolated P+ Dolphin interactively"

gui:
	PYTHONPATH=src $(PYTHON) -m pplus_lag_test gui

exe:
	$(PYTHON) scripts/build_exe.py

check-host:
	$(PYTHON) -I -m unittest discover -s tests/host -v

verify-payload:
	$(PYTHON) -I scripts/verify_payload.py

audit:
	PYTHONPATH=src $(PYTHON) -m pplus_lag_test audit

bench:
	PYTHONPATH=src $(PYTHON) -m pplus_lag_test bench --mock

boot-check:
	$(PYTHON) -I scripts/emu.py boot-check

run:
	$(PYTHON) -I scripts/emu.py run
