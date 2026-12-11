#!/usr/bin/env bash
# One line every 5s: llm consumer-group lag next to what the autoscaler wants
# and what is running. Run it beside `make loadtest TARGET=k3d` and the scaling
# decision is visible as it happens -- the evidence the README describes.
set -euo pipefail
NS=orchestrator
GROUP=workflow-workers-llm_call

printf '%-8s %8s %8s %8s\n' time lag desired running
while true; do
  lag=$(kubectl -n "$NS" exec deploy/kafka -- kafka-consumer-groups \
          --bootstrap-server kafka:29092 --describe --group "$GROUP" 2>/dev/null \
        | awk '$1 == "'"$GROUP"'" && $6 ~ /^[0-9]+$/ { s += $6 } END { print s + 0 }')
  # KEDA names the HPA it creates keda-hpa-<scaledobject>.
  desired=$(kubectl -n "$NS" get hpa keda-hpa-llm-worker -o jsonpath='{.status.desiredReplicas}' 2>/dev/null || echo "?")
  running=$(kubectl -n "$NS" get deploy llm-worker -o jsonpath='{.status.readyReplicas}' 2>/dev/null || echo "?")
  printf '%-8s %8s %8s %8s\n' "$(date +%H:%M:%S)" "$lag" "${desired:-?}" "${running:-0}"
  sleep 5
done
