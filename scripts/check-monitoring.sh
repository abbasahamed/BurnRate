#!/usr/bin/env bash
# Read-only guard and post-rollout checks for the pinned local monitoring stack.
set -euo pipefail
k() { kubectl --context kind-mlcost "$@"; }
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
    k -n monitoring get prometheus "$prom" -o json | jq -e '
      .spec.retention == "7d" and .spec.retentionSize == "6442450944B"' >/dev/null
    claim=$(k -n monitoring get pod "prometheus-$prom-0" -o json | jq -er '
      .spec as $pod |
      ($pod.containers[] | select(.name=="prometheus") | .volumeMounts[]
        | select(.mountPath=="/prometheus") | .name) as $data |
      $pod.volumes[] | select(.name==$data) | .persistentVolumeClaim.claimName')
    k -n monitoring get pvc "$claim" -o json | jq -e '
      .status.phase == "Bound" and .spec.storageClassName == "standard"
      and .spec.resources.requests.storage == "8Gi"
      and .spec.accessModes == ["ReadWriteOnce"]' >/dev/null
    k -n opencost rollout status deployment/opencost --timeout=180s
    k -n opencost get deployment opencost -o json | jq -e '
      any(.spec.template.spec.containers[].env[]?;
        .name=="PROMETHEUS_QUERY_RESOLUTION_SECONDS" and .value=="60")' >/dev/null
    echo "PASS: Prometheus uses bound claim $claim and OpenCost queries at 60s"
    ;;
  *) echo "usage: $0 [preflight|live]" >&2; exit 2 ;;
esac
