SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
.DELETE_ON_ERROR:
MAKEFLAGS += --warn-undefined-variables --no-builtin-rules

UV ?= uv
NGROK ?= ngrok
NGROK_URL ?= thorough-sawfish-urgently.ngrok-free.app
# Backgrounds that need a depth map, e.g. make nearness BACKGROUNDS="data/catalog/e_v1/backgrounds/*.png"
BACKGROUNDS ?= data/catalog/*/backgrounds/*.png

##@ General

.PHONY: help
help: ## Show available targets
	@[ -t 1 ] && [ -z "$${NO_COLOR:-}" ] && [ "$${TERM:-}" != dumb ] && color=1 || color=0; \
	awk -v color=$$color ' \
		BEGIN { FS = ":.*## "; if (color) { bold = "\033[1m"; cyan = "\033[36m"; reset = "\033[0m" } \
		        printf "Usage: make %s<target>%s\n", cyan, reset } \
		/^##@/ { printf "\n%s%s%s\n", bold, substr($$0, 5), reset } \
		/^[a-zA-Z0-9_-]+:.*## / { printf "  %s%-16s%s %s\n", cyan, $$1, reset, $$2 } \
	' $(MAKEFILE_LIST)

##@ Setup

.PHONY: setup
setup: ## Install dependencies
	$(UV) sync

.PHONY: setup-catalog
setup-catalog: ## Also install the depth model tools (torch) for new backgrounds
	$(UV) sync --extra catalog

##@ Development

.PHONY: dev
dev: ## Start the service on http://127.0.0.1:8300, with the settings in .env
	$(UV) run $(if $(wildcard .env),--env-file .env) python -m shotloom

.PHONY: tunnel
tunnel: ## Give the running service a public HTTPS address, NGROK_URL, through ngrok
	$(UV) run $(if $(wildcard .env),--env-file .env) sh -c 'exec $(NGROK) http "$${SHOTLOOM_PORT:-8300}" --url=$(NGROK_URL)'

.PHONY: key
key: ## Print a new random API key
	@$(UV) run python -c "import secrets; print(secrets.token_urlsafe(32))"

.PHONY: test
test: ## Run the test suite
	$(UV) run pytest

.PHONY: build
build: ## Build the wheel into dist/
	$(UV) build --wheel

##@ Catalog

.PHONY: nearness
nearness: ## Write depth maps for BACKGROUNDS (needs setup-catalog)
	$(UV) run python -m shotloom.nearness $(BACKGROUNDS)

##@ Cleanup

.PHONY: clean
clean: ## Remove build output and caches (never touches data/)
	rm -rf dist .pytest_cache
	find . -name __pycache__ -not -path "./.venv/*" -exec rm -rf {} +
