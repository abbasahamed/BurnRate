# BurnRate Makefile
#
# Development targets (task 0.1). Platform targets (up, down, status, forward, seed, run,
# e2e, demo) are added by task 1.1 and later; keep this file the single entry point.

.DEFAULT_GOAL := help
UV ?= uv

.PHONY: help sync lint fmt fmt-check typecheck test test-unit test-integration check

help: ## Show available targets
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

sync: ## Install all dependencies and extras from uv.lock
	$(UV) sync --all-extras --locked

lint: ## Ruff lint
	$(UV) run ruff check .

fmt: ## Format code with ruff
	$(UV) run ruff format .

fmt-check: ## Check formatting
	$(UV) run ruff format --check .

typecheck: ## mypy --strict on src/
	$(UV) run mypy src

test: ## All tests except e2e (integration tests need Docker)
	$(UV) run pytest -m "not e2e"

test-unit: ## Unit and contract tests only (no Docker)
	$(UV) run pytest -m "not integration and not e2e"

test-integration: ## Integration tests against a throwaway PostgreSQL 17 container
	$(UV) run pytest -m integration

check: lint fmt-check typecheck test ## Everything CI runs before a PR

include make/platform.mk
-include make/workloads.mk make/kyverno.mk
