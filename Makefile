#!/usr/bin/make -f

SHELL := /bin/sh
.DEFAULT_GOAL := check

PYTHON ?= python3
UV ?= uv
# uv installs the tools pinned in uv.lock into .venv, never system-wide, and
# stops when the lock file no longer matches pyproject.toml.
RUN := $(UV) run --locked

.PHONY: check check-static fmt fmt-check lint types lint-workflows yaml markdown privacy-check test test-integration tools

check: check-static test

check-static: fmt-check lint types lint-workflows yaml markdown privacy-check

fmt:
	$(RUN) ruff check --select I --fix .
	$(RUN) ruff format .

fmt-check:
	$(RUN) ruff format --check .

lint:
	$(RUN) ruff check .

types:
	$(RUN) mypy

lint-workflows:
	$(RUN) actionlint

yaml:
	$(RUN) yamllint --strict .

markdown:
	$(RUN) rumdl check .

# The repository is public: no file may name a host, client or address of the
# operator's fleet. The scan has to know the fleet, so it lives in the
# operator's private repository next to this checkout, which also installs it
# as a pre-push hook; without it, as in CI, the scan is skipped.
PRIVACY_CHECK ?= ../herramientas-proyectos/comprobar-privacidad.py
privacy-check:
	@if [ -f "$(PRIVACY_CHECK)" ]; then $(PYTHON) "$(PRIVACY_CHECK)" .; \
		else echo "privacy-check: no $(PRIVACY_CHECK); fleet-name scan skipped"; fi

# One worker per CPU: most tests run the script on a fixture tree of their own.
test:
	$(RUN) pytest -n auto

# Runs the real olddefconfig, so it needs a complete kernel tree with a .config.
test-integration:
	@test -f "$(KERNEL_TEST_SRCDIR)/.config" || \
		{ echo "set KERNEL_TEST_SRCDIR to a kernel tree with a .config" >&2; exit 2; }
	KERNEL_TEST_SRCDIR="$(KERNEL_TEST_SRCDIR)" $(RUN) pytest -n auto tests/test_kernel_integration.py

tools:
	$(UV) sync --locked
