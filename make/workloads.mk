# Sample ML workload targets (task 1.2, Claude Code).
#
# Works standalone (make -f make/workloads.mk seed) or included from the root Makefile
# (include make/workloads.mk); the root Makefile include is added by its integrator (Codex).
# Every kubectl call uses KUBE_CONTEXT explicitly; nothing creates or deletes the cluster.

UV ?= uv
KUBE_CONTEXT ?= kind-mlcost
KIND_CLUSTER ?= mlcost
EXPERIMENTS ?= 12
OVER ?= 2h
MAX_PARALLEL ?= 2
TRAFFIC_DURATION ?= 30m
TRAFFIC_RPS ?= 2
GENERATE = $(UV) run python workloads/generate.py --context $(KUBE_CONTEXT)
WORKLOAD_TEST_DEPS = --with-requirements workloads/images/trainer/requirements.txt \
	--with-requirements workloads/images/inference/requirements.txt --with pytest --with httpx

.PHONY: images images-multiarch workloads-deploy seed traffic workloads-test

images: ## Build the trainer and inference images and load them into kind
	$(GENERATE) images --cluster $(KIND_CLUSTER)

images-multiarch: ## Check that both images build for linux/amd64 and linux/arm64
	$(GENERATE) images-multiarch

workloads-deploy: ## Deploy MLflow, inference, the scheduled experiment and the sandbox Job
	$(GENERATE) deploy

seed: workloads-deploy ## Launch EXPERIMENTS training Jobs spread over OVER
	$(GENERATE) seed --experiments $(EXPERIMENTS) --over $(OVER) --max-parallel $(MAX_PARALLEL)

traffic: ## Send controlled inference traffic for TRAFFIC_DURATION
	$(GENERATE) traffic --duration $(TRAFFIC_DURATION) --rps $(TRAFFIC_RPS)

workloads-test: ## Unit tests for the trainer and inference code (image dependencies)
	$(UV) run --no-project $(WORKLOAD_TEST_DEPS) python -m pytest -q -p no:cacheprovider \
		--rootdir workloads -c /dev/null workloads/tests
