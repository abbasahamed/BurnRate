#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
file=.forward.pid
action=${1:?expected start, stop or urls}
case "$action" in
  start|stop|urls) ;;
  *) exit 2 ;;
esac

# A stale pid must never stop an unrelated process.
ours() {
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  local command
  command=$(ps -ww -p "$1" -o command=) || return 1
  [[ "$command" == *"kubectl --context kind-mlcost -n $2 port-forward --address 127.0.0.1 svc/$3 $4:$5" ]]
}

service() {
  local ns=$1 svc=$2 port=$3 target=$4 optional=${5:-} pid log found
  if [[ "$action" == urls ]]; then
    echo "$svc ($ns) http://127.0.0.1:$port $optional"
    return
  fi
  pid=$(awk -v port="$port" '$2 == port {print $1}' "$file")
  if ours "$pid" "$ns" "$svc" "$port" "$target"; then
    if [[ "$action" == stop ]]; then kill "$pid"; fi
    return
  fi
  if [[ "$action" == stop ]]; then return; fi
  if [[ -n "$optional" ]]; then
    found=$(kubectl --context kind-mlcost -n "$ns" get service "$svc" --ignore-not-found -o name)
    if [[ -z "$found" ]]; then echo "Skipping $svc (not installed)"; return; fi
  fi
  log=".forward-$port.log"
  nohup kubectl --context kind-mlcost -n "$ns" port-forward --address 127.0.0.1 \
    "svc/$svc" "$port:$target" >"$log" 2>&1 </dev/null &
  pid=$!
  sed -i.bak "/ $port$/d" "$file"
  rm -f "$file.bak"
  echo "$pid $port" >>"$file"
  for ((i=0; i<100; i++)); do
    if grep -q '^Forwarding from' "$log"; then echo "$svc http://127.0.0.1:$port"; return; fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  cat "$log" >&2
  return 1
}

if [[ "$action" == start ]]; then touch "$file"; fi
if [[ "$action" == stop && ! -f "$file" ]]; then exit 0; fi
service monitoring kube-prometheus-stack-grafana 3000 80
service monitoring kube-prometheus-stack-prometheus 9090 9090
service opencost opencost 9091 9090
service opencost opencost 9003 9003
service mlflow mlflow 5000 5000 optional
service mlcost mlcost-api 8080 8080 optional
if [[ "$action" == stop ]]; then rm -f "$file"; fi
