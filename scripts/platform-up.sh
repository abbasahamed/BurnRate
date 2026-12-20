#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source deploy/platform/versions.env
export KIND_EXPERIMENTAL_PROVIDER=docker
clusters=$(kind get clusters)
if ! grep -qx mlcost <<<"$clusters"; then
  kind create cluster --name mlcost --config deploy/kind/kind-config.yaml --image "$KIND_IMAGE" --wait 180s
fi
k() { kubectl --context kind-mlcost "$@"; }
# Never let an ordinary upgrade discard the existing emptyDir TSDB.
scripts/check-monitoring.sh preflight
k get nodes -L kind.mlcost/pool,node.kubernetes.io/instance-type
for ns in monitoring opencost kyverno ml-train ml-serve ml-sandbox mlcost mlflow; do
  k create namespace "$ns" --dry-run=client -o yaml | k apply -f -
done

ensure_secret() {
  local ns=$1 name=$2 key=$3 existing
  shift 3
  existing=$(k -n "$ns" get secret "$name" --ignore-not-found -o name)
  if [[ -z "$existing" ]]; then
    openssl rand -hex 24 | tr -d '\n' | k -n "$ns" create secret generic "$name" \
      --from-file="$key=/dev/stdin" "$@"
  fi
}
ensure_secret mlcost postgres password
ensure_secret monitoring grafana-admin admin-password --from-literal=admin-user=admin
k apply -f deploy/platform/postgres.yaml

install_chart() {
  local chart=$1 namespace=$2 version=$3 release=${1#*/}
  if [[ -n "${PLATFORM_CHART_DIR:-}" ]]; then
    chart="$PLATFORM_CHART_DIR/$release"
    grep -Fxq "version: $version" "$chart/Chart.yaml" || {
      echo "Expected $release $version in $chart" >&2
      return 1
    }
  fi
  helm upgrade --install "$release" "$chart" --kube-context kind-mlcost \
    --namespace "$namespace" --version "$version" --wait --timeout 10m \
    -f "deploy/platform/$release.values.yaml"
}
if [[ -z "${PLATFORM_CHART_DIR:-}" ]]; then
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
  helm repo add opencost https://opencost.github.io/opencost-helm-chart
  helm repo add kyverno https://kyverno.github.io/kyverno/
  helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/
fi
install_chart prometheus-community/kube-prometheus-stack monitoring "$STACK_VERSION"
install_chart metrics-server/metrics-server kube-system "$METRICS_VERSION"
# Prometheus is created asynchronously by the operator. OpenCost exits if it cannot query it.
prom=statefulset/prometheus-kube-prometheus-stack-prometheus
k -n monitoring wait --for=create "$prom" --timeout=180s
k -n monitoring rollout status "$prom" --timeout=600s
install_chart opencost/opencost opencost "$OPENCOST_VERSION"
install_chart kyverno/kyverno kyverno "$KYVERNO_VERSION"
k -n mlcost rollout status statefulset/postgres --timeout=300s
