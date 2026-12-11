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
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

for bin in docker k3d kubectl; do
  command -v "$bin" >/dev/null || { echo "missing: $bin (brew install k3d kubectl)"; exit 1; }
done
[ -f .env ] || { echo "no .env; run 'make env' first"; exit 1; }

if ! k3d cluster get "$CLUSTER" >/dev/null 2>&1; then
  echo "--- creating k3d cluster $CLUSTER"
  # Traefik is k3s's bundled ingress. Nothing here uses an Ingress, and it
  # costs a few hundred MB on a laptop.
  k3d cluster create "$CLUSTER" --wait --k3s-arg "--disable=traefik@server:0"
fi
kubectl config use-context "k3d-$CLUSTER" >/dev/null

echo "--- building images"
# Tagged :dev and imported straight into the cluster's containerd, so no
# registry is involved. imagePullPolicy: IfNotPresent in the manifests is what
# stops the kubelet trying to pull orchestrator/orchestrator:dev from Docker Hub.
docker build -q -t orchestrator/orchestrator:dev -f services/orchestrator/Dockerfile .
docker build -q -t orchestrator/llm-gateway:dev  -f services/llm-gateway/Dockerfile .
docker build -q -t orchestrator/api-gateway:dev  -f services/api-gateway/Dockerfile .
docker build -q -t orchestrator/worker:dev       -f services/workers/Dockerfile .
k3d image import -c "$CLUSTER" \
  orchestrator/orchestrator:dev orchestrator/llm-gateway:dev \
  orchestrator/api-gateway:dev orchestrator/worker:dev

# k3d prints "Successfully imported" even when containerd inside the node
# failed to write the layers (seen with a full Docker Desktop disk: "failed to
# perform sync ... input/output error"). The pods would then sit in
# ErrImageNeverPull / ImagePullBackOff with nothing pointing back here, so ask
# the node directly instead of trusting the message.
imported="$(docker exec "k3d-$CLUSTER-server-0" crictl images 2>/dev/null || true)"
for img in orchestrator llm-gateway api-gateway worker; do
  if ! grep -q "orchestrator/$img " <<<"$imported"; then
    echo "image orchestrator/$img:dev is not in the cluster after import."
    echo "Usually Docker Desktop's disk is full: check 'docker system df',"
    echo "then 'docker builder prune -f' and 'docker image prune -f', and re-run."
    exit 1
  fi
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
# would leave the old code running.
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
