#!/usr/bin/env bash
# Read-only guard and post-rollout checks for the pinned local monitoring stack.
set -euo pipefail
k() { kubectl --context kind-mlcost "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
check() {
  jq -e "$2" <<<"$1" >/dev/null || fail "$3"
}
prom=kube-prometheus-stack-prometheus
case "${1:-live}" in
  preflight)
    crd=$(k get crd prometheuses.monitoring.coreos.com --ignore-not-found -o name)
    if [[ -z "$crd" ]]; then exit 0; fi
    current=$(k -n monitoring get prometheus "$prom" --ignore-not-found -o json)
    if [[ -z "$current" ]]; then exit 0; fi
    if ! jq -e '.spec.storage.volumeClaimTemplate.spec |
      .storageClassName == "standard" and .resources.requests.storage == "8Gi"
      and .accessModes == ["ReadWriteOnce"]' <<<"$current" >/dev/null; then
      echo "STOP: Prometheus storage migration required. See docs/monitoring-transition.md." >&2
      exit 1
    fi
    ;;
  live)
    config=$(k -n monitoring get prometheus "$prom" -o json) || fail "Cannot read Prometheus resource"
    check "$config" '.spec.retention == "7d"' "Expected Prometheus retention 7d"
    check "$config" '.spec.retentionSize == "6442450944B"' "Expected retentionSize 6442450944B"
    claim=$(k -n monitoring get pod "prometheus-$prom-0" -o json | jq -er '
      .spec as $pod |
      ($pod.containers[] | select(.name=="prometheus") | .volumeMounts[]
        | select(.mountPath=="/prometheus") | .name) as $data |
      $pod.volumes[] | select(.name==$data) | .persistentVolumeClaim.claimName |
      select(type=="string" and length>0)') || fail "Expected /prometheus mounted from a PVC"
    pvc=$(k -n monitoring get pvc "$claim" -o json) || fail "Cannot read PVC $claim"
    check "$pvc" '.status.phase == "Bound"' "Expected PVC $claim phase Bound"
    check "$pvc" '.spec.storageClassName == "standard"' "Expected PVC $claim class standard"
    check "$pvc" '.spec.resources.requests.storage == "8Gi"' "Expected PVC $claim request 8Gi"
    check "$pvc" '.spec.accessModes == ["ReadWriteOnce"]' "Expected PVC $claim ReadWriteOnce"
    k -n opencost rollout status deployment/opencost --timeout=180s || fail "OpenCost rollout incomplete"
    deployment=$(k -n opencost get deployment opencost -o json) || fail "Cannot read OpenCost deployment"
    check "$deployment" 'any(.spec.template.spec.containers[].env[]?;
      .name=="PROMETHEUS_QUERY_RESOLUTION_SECONDS" and .value=="60")' "Expected OpenCost resolution 60 seconds"
    echo "PASS: Prometheus uses bound claim $claim and OpenCost queries at 60s"
    ;;
  *) echo "usage: $0 [preflight|live]" >&2; exit 2 ;;
esac
