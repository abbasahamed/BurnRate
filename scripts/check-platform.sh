#!/usr/bin/env bash
# Independent of make forward. Use ephemeral loopback ports for this check.
set -euo pipefail
k() { kubectl --context kind-mlcost "$@"; }
tmp=$(mktemp -d)
pids=()
trap '
  rc=$?
  for pid in "${pids[@]:-}"; do
    if [[ -n "$pid" ]]; then kill "$pid" 2>/dev/null || true; fi
  done
  rm -rf "$tmp"
  if ((rc)); then echo "FAIL: platform verification" >&2; fi
' EXIT
trap 'exit 1' INT TERM

forward() {
  local ns=$1 svc=$2 remote=$3 log="$tmp/$2-$3" pid
  kubectl --context kind-mlcost -n "$ns" port-forward --address 127.0.0.1 \
    "svc/$svc" ":$remote" >"$log" 2>&1 &
  pid=$!
  pids+=("$pid")
  for ((i=0; i<100; i++)); do
    port=$(sed -n 's/^Forwarding from 127.0.0.1:\([0-9]*\) .*/\1/p' "$log")
    if [[ -n "$port" ]]; then return; fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  cat "$log" >&2
  return 1
}
get() { curl --fail --silent --show-error --max-time 30 "http://127.0.0.1:$1$2"; }

k get namespace ml-train ml-serve ml-sandbox mlcost mlflow
k wait --for=condition=Ready nodes --all --timeout=180s
k get nodes -o json | jq -e '
  (.items | length == 3) and
  all(.items[]; .spec.providerID == ("kind://docker/mlcost/" + .metadata.name))' >/dev/null
for pool in train serve; do
  k get nodes -l "kind.mlcost/pool=$pool,node.kubernetes.io/instance-type=m5.xlarge" \
    -o json | jq -e '.items | length == 1' >/dev/null
done
k -n monitoring rollout status statefulset/prometheus-kube-prometheus-stack-prometheus --timeout=300s
k -n kyverno wait --for=condition=Available deployment --all --timeout=300s
for ns in monitoring opencost mlcost kyverno kube-system local-path-storage; do
  k -n "$ns" wait --for=condition=Ready pods --field-selector=status.phase!=Succeeded \
    --all --timeout=300s
done
for controller in admission background cleanup reports; do
  k -n kyverno rollout status "deployment/kyverno-$controller-controller" --timeout=120s
done
"$(dirname "$0")/check-monitoring.sh" live
k -n opencost get configmap custom-pricing-model -o json | jq -e '
  .data | .CPU == "0.031611" and .RAM == "0.004237" and .GPU == "0.95" and .storage == "0.00005479"'
k -n mlcost exec postgres-0 -- sh -ec \
  'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U mlcost -d mlcost -Atc "SHOW server_version_num"' \
  | grep -E '^17[0-9]{4}$'
forward monitoring kube-prometheus-stack-grafana 80
get "$port" /api/health | jq -e '.database == "ok"'
forward monitoring kube-prometheus-stack-prometheus 9090
prom=$port
forward opencost opencost 9003
api=$port
forward opencost opencost 9090
get "$port" / >"$tmp/ui.html"
test -s "$tmp/ui.html"

# The first scrape can contain partial data while OpenCost initializes its cache.
check_rate() {
  get "$prom" "/api/v1/query?query=$1" | jq -e --argjson rate "$2" '
    .data.result | length == 3 and all(.[]; (.value[1] | tonumber) == $rate)' >/dev/null
}

echo "Waiting for OpenCost scrapes and positive namespace allocations..."
for ((i=0; i<40; i++)); do
  if get "$prom" '/api/v1/query?query=up%7Bnamespace%3D%22opencost%22%7D' \
       | jq -e 'any(.data.result[]; .value[1] == "1")' >/dev/null &&
     check_rate node_cpu_hourly_cost 0.031611 &&
     check_rate node_ram_hourly_cost 0.004237 &&
     get "$api" '/allocation?window=1h&aggregate=namespace' >"$tmp/allocation.json" &&
     jq -e '.code == 200 and all(.data[][]; .totalCost >= 0)
       and any(.data[][]; (.properties.namespace // "") != "" and .totalCost > 0)' \
       "$tmp/allocation.json" >/dev/null; then
    jq -r '.data[][] | [.name, .totalCost] | @tsv' "$tmp/allocation.json"
    echo "PASS: platform Ready, Prometheus scraping OpenCost, namespace costs available"
    exit 0
  fi
  sleep 10
done
exit 1
