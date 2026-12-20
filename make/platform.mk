include deploy/platform/versions.env

.PHONY: up down status forward unforward
up: ## Create or upgrade the local mlcost platform
	@scripts/platform-up.sh

down: unforward ## Destroy mlcost and all its data (coordinate first)
	KIND_EXPERIMENTAL_PROVIDER=docker kind delete cluster --name mlcost

status: ## List pods and local forwarding URLs
	@kubectl --context kind-mlcost get pods -A
	@scripts/platform-forward.sh urls

forward: ## Start local service forwards
	@scripts/platform-forward.sh start

unforward: ## Stop this checkout's platform forwards
	@scripts/platform-forward.sh stop
