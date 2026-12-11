#!/usr/bin/env bash
# Bring the whole system up on a local k3s cluster (k3d runs k3s inside Docker,
# which is the only way k3s runs on a Mac).
#
#   make k8s-up       idempotent: re-running rebuilds images and re-applies
#   make k8s-down     deletes the cluster and everything in it
#
# Needs docker, k3d and kubectl:  brew install k3d kubectl
set -euo pipefail

CLUSTER=orchestrator
NS=orchestrator
KEDA_VERSION=2.21.0
REGISTRY=orchestrator-registry
REGISTRY_PORT=5050
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

for bin in docker k3d kubectl; do
  command -v "$bin" >/dev/null || { echo "missing: $bin (brew install k3d kubectl)"; exit 1; }
done
[ -f .env ] || { echo "no .env; run 'make env' first"; exit 1; }

# A registry k3d runs next to the cluster. Images are pushed to it from the
# host as localhost:5050/... and the cluster pulls them as
# k3d-orchestrator-registry:5050/..., the same way it would pull from any
# real registry. This replaced `k3d image import`, which streams a tarball into
# the node and failed on Docker Desktop twice: once with an I/O error while
# still printing "Successfully imported", once by hanging in --mode direct.
if ! k3d registry get "$REGISTRY" >/dev/null 2>&1; then
  echo "--- creating registry $REGISTRY on localhost:$REGISTRY_PORT"
  k3d registry create "$REGISTRY" --port "$REGISTRY_PORT"
fi

if ! k3d cluster get "$CLUSTER" >/dev/null 2>&1; then
  echo "--- creating k3d cluster $CLUSTER"
  # Traefik is k3s's bundled ingress. Nothing here uses an Ingress, and it
  # costs a few hundred MB on a laptop.
  k3d cluster create "$CLUSTER" --wait \
    --registry-use "k3d-$REGISTRY:$REGISTRY_PORT" \
    --k3s-arg "--disable=traefik@server:0"
fi
kubectl config use-context "k3d-$CLUSTER" >/dev/null

# A cluster created before the registry existed cannot pull from it, and the
# pods would only say ImagePullBackOff. k3d writes the mirror into the node's
# registries.yaml, so its absence is checkable.
if ! docker exec "k3d-$CLUSTER-server-0" cat /etc/rancher/k3s/registries.yaml 2>/dev/null \
     | grep -q "k3d-$REGISTRY"; then
  echo "cluster $CLUSTER was created without the registry; run 'make k8s-down' and re-run."
  exit 1
fi

echo "--- building and pushing images"
for svc in orchestrator llm-gateway api-gateway worker; do
  dockerfile="services/$svc/Dockerfile"
  [ "$svc" = worker ] && dockerfile=services/workers/Dockerfile
  docker build -q -t "localhost:$REGISTRY_PORT/orchestrator/$svc:dev" -f "$dockerfile" . >/dev/null
  docker push -q "localhost:$REGISTRY_PORT/orchestrator/$svc:dev" >/dev/null
  echo "  pushed orchestrator/$svc:dev"
done

echo "--- installing KEDA $KEDA_VERSION"
# Server-side apply: KEDA's CRDs exceed the 256KB annotation limit that a
# client-side apply writes for last-applied-configuration.
kubectl apply --server-side --force-conflicts \
  -f "https://github.com/kedacore/keda/releases/download/v${KEDA_VERSION}/keda-${KEDA_VERSION}.yaml" >/dev/null
# First run pulls KEDA's images; on a slow connection that alone can take minutes.
kubectl -n keda rollout status deploy/keda-operator --timeout=600s
kubectl -n keda rollout status deploy/keda-metrics-apiserver --timeout=600s

echo "--- applying manifests"
kubectl apply -f k8s/00-namespace.yaml >/dev/null
# From .env, never from a file in k8s/. dry-run + apply makes it an upsert, so
# a rotated JWT_SECRET is picked up on the next run of this script.
jwt="$(grep '^JWT_SECRET=' .env | cut -d= -f2-)"
gemini="$(grep '^GEMINI_API_KEY=' .env | cut -d= -f2- || true)"
[ -n "$jwt" ] || { echo "JWT_SECRET is empty in .env"; exit 1; }
kubectl -n "$NS" create secret generic app-secrets \
  --from-literal=JWT_SECRET="$jwt" --from-literal=GEMINI_API_KEY="$gemini" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
# The topics Job is immutable once created; delete a finished one so a re-run
# applies cleanly. It is idempotent, so running it again changes nothing.
kubectl -n "$NS" delete job kafka-topics --ignore-not-found >/dev/null
kubectl apply -f k8s/

# New images under the same :dev tag do not change the pod spec, so apply alone
# would leave the old code running. The restart makes new pods, and
# imagePullPolicy: Always makes them pull what was just pushed.
kubectl -n "$NS" rollout restart deploy/orchestrator deploy/llm-gateway deploy/api-gateway \
  deploy/llm-worker deploy/tool-worker deploy/router-worker >/dev/null

echo "--- waiting for the stack"
kubectl -n "$NS" wait --for=condition=complete job/kafka-topics --timeout=600s
for d in orchestrator llm-gateway api-gateway llm-worker tool-worker router-worker; do
  kubectl -n "$NS" rollout status "deploy/$d" --timeout=600s
done
kubectl -n "$NS" get pods
kubectl -n "$NS" get scaledobject,hpa

cat <<'MSG'

Up. Point everything that talks to localhost:4000 at the cluster:

  make k8s-forward                 # api-gateway -> localhost:4000 (leave running)
  make seed && make token          # same targets as with compose
  make k8s-watch                   # lag vs replicas, every 5s (second terminal)
  make loadtest USERS=30 TARGET=k3d
MSG
