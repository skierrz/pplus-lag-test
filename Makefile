-include local.mk

PYTHON ?= python3

.PHONY: help check-host boot-check verify-payload audit run

help:
	@echo "Targets:"
	@echo "  make check-host       Run host-side unit tests (no emulator or USB required)"
	@echo "  make verify-payload   Live D3D Dolphin verification of the P+ 3.2.1 lag-test payload"
	@echo "  make audit            Audit local Brawl Online / Project+ Dolphin settings and displays"
	@echo "  make boot-check       Boot isolated P+ Dolphin to Training CSS via harness"
	@echo "  make run              Launch isolated P+ Dolphin interactively"

check-host:
	$(PYTHON) -I -m unittest discover -s tests/host -v

verify-payload:
	$(PYTHON) -I scripts/verify_payload.py

audit:
	PYTHONPATH=src $(PYTHON) -m pplus_lag_test audit

boot-check:
	$(PYTHON) -I scripts/emu.py boot-check

run:
	$(PYTHON) -I scripts/emu.py run
