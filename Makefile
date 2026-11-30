-include local.mk

PYTHON ?= python3

.PHONY: help check-host boot-check run

help:
	@echo "Targets:"
	@echo "  make check-host   Run host-side unit tests (no emulator required)"
	@echo "  make boot-check   Boot isolated P+ Dolphin to Training CSS via harness"
	@echo "  make run          Launch isolated P+ Dolphin interactively"

check-host:
	$(PYTHON) -I -m unittest discover -s tests/host -v

boot-check:
	$(PYTHON) -I scripts/emu.py boot-check

run:
	$(PYTHON) -I scripts/emu.py run
