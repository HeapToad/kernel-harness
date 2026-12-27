# SPDX-License-Identifier: GPL-2.0-or-later
#
# Convenience targets only: they run offline/temp-dir tests and static recipe
# validation. They never touch data/, delete files, or use sudo/network.

PYTHON ?= python3
PY := PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -B
HARNESS := kernel-harness.py

.PHONY: test recipe-validate check

test:
	$(PY) -m unittest discover -s tests -v

recipe-validate:
	$(PY) $(HARNESS) recipe validate

check: test recipe-validate
