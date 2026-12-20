#!/usr/bin/make -f

SHELL := /bin/sh
.DEFAULT_GOAL := check

GO ?= go
PYTHON ?= python3

# Analysis tools are installed by make tools under bin/, never system-wide.
SHFMT_VERSION := v3.15.0
ACTIONLINT_VERSION := v1.7.12
RUFF_VERSION := 0.17.7
MYPY_VERSION := 2.4.1
YAMLLINT_VERSION := 1.38.0
# The PyPI wheel that carries the shellcheck 0.12.0 binary.
SHELLCHECK_PY_VERSION := 0.12.0.1
MARKDOWNLINT_VERSION := 0.50.1

TOOLS_VENV := $(CURDIR)/bin/tools-venv
export PATH := $(CURDIR)/bin:$(TOOLS_VENV)/bin:$(CURDIR)/bin/node/node_modules/.bin:$(PATH)

# Tracked files plus new ones not yet added. Git already ignores the linux-*/
# snapshots and bin/, which hold thousands of files that are not ours.
ls_files = $(shell git ls-files --cached --others --exclude-standard -- $(1))
SH_FILES := $(call ls_files,'*.sh')
MD_FILES := $(call ls_files,'*.md')
YAML_FILES := $(call ls_files,'*.yml' '*.yaml')

.PHONY: check check-static fmt fmt-check lint-shell lint-python types lint-workflows yaml markdown privacy-check
.PHONY: test tools tools-go tools-python tools-node

check: check-static test

check-static: fmt-check lint-shell lint-python types lint-workflows yaml markdown privacy-check

# shfmt reads its layout from .editorconfig as long as no layout flag is given.
fmt:
	shfmt -w $(SH_FILES)
	ruff check --select I --fix .
	ruff format .

fmt-check:
	shfmt -d $(SH_FILES)
	ruff format --check .

lint-shell:
	@for file in $(SH_FILES); do bash -n "$$file" || exit 1; done
	shellcheck $(SH_FILES)

lint-python:
	ruff check .

types:
	mypy

lint-workflows:
	actionlint

yaml:
	yamllint --strict $(YAML_FILES)

markdown:
	markdownlint --config .markdownlint.yml $(MD_FILES)

# The repository is public: no file may name a host, client or address of the
# operator's fleet. The scan has to know the fleet, so it lives in the
# operator's private repository next to this checkout, which also installs it
# as a pre-push hook; without it, as in CI, the scan is skipped.
PRIVACY_CHECK ?= ../herramientas-proyectos/comprobar-privacidad.py
privacy-check:
	@if [ -f "$(PRIVACY_CHECK)" ]; then $(PYTHON) "$(PRIVACY_CHECK)" .; \
		else echo "privacy-check: no $(PRIVACY_CHECK); fleet-name scan skipped"; fi

test:
	bash tests/test-performance-controls.sh
	$(PYTHON) -m unittest discover -s tests

tools: tools-go tools-python tools-node

tools-go:
	GOBIN=$(CURDIR)/bin $(GO) install mvdan.cc/sh/v3/cmd/shfmt@$(SHFMT_VERSION)
	GOBIN=$(CURDIR)/bin $(GO) install github.com/rhysd/actionlint/cmd/actionlint@$(ACTIONLINT_VERSION)

tools-python:
	$(PYTHON) -m venv "$(TOOLS_VENV)"
	"$(TOOLS_VENV)/bin/python" -m pip install --disable-pip-version-check \
		ruff==$(RUFF_VERSION) mypy==$(MYPY_VERSION) yamllint==$(YAMLLINT_VERSION) \
		shellcheck-py==$(SHELLCHECK_PY_VERSION)

tools-node:
	npm install --prefix "$(CURDIR)/bin/node" --no-audit --no-fund --save-exact \
		markdownlint-cli@$(MARKDOWNLINT_VERSION)
