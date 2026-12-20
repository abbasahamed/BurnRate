# Kyverno label policy targets (task 1.3, Claude Code).
#
# Works standalone (make -f make/kyverno.mk policy-test) or included from the root Makefile
# (include make/kyverno.mk); the root Makefile include is added by its integrator (Codex).
#
# Needs the Kyverno CLI (brew install kyverno). The policies are CEL ValidatingPolicies
# (policies.kyverno.io/v1), verified with Kyverno CLI 1.20.0.

KYVERNO ?= kyverno
UV ?= uv
KYVERNO_POLICY_DIR ?= deploy/policies/kyverno

.PHONY: policy-test

policy-test: ## Kyverno CLI tests for the ml-* label policies
	@command -v $(KYVERNO) >/dev/null || { echo "kyverno CLI not found: brew install kyverno" >&2; exit 1; }
	@$(KYVERNO) version | head -1
	$(KYVERNO) test $(KYVERNO_POLICY_DIR)/tests
	$(UV) run python $(KYVERNO_POLICY_DIR)/tests/check_failures.py $(KYVERNO)
