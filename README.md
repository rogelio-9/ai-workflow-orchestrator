# AI Workflow Orchestrator

A distributed engine for running multi-step LLM workflows defined as directed
acyclic graphs (DAGs). You build a workflow in a visual editor, run it, and get
a full trace of every step: its input, output, latency, token usage, and retry
history.

Steps aren't run in a single process loop. Each one is published to Kafka and
executed by an independent worker, so a workflow behaves like a distributed job
that can scale horizontally. Every run is pinned to an immutable snapshot of the
graph it executed, so editing a workflow never changes the history of past runs.

![status](https://img.shields.io/badge/tests-249%20passing-2f9e44)
![python](https://img.shields.io/badge/python-3.12-3776ab)
![typescript](https://img.shields.io/badge/typescript-5-3178c6)

---

## What it does

- **Define workflows as DAGs.** Nodes are one of three step types (`llm_call`,
  `tool_call`, `router`) and are connected through `depends_on`. Graphs are
  validated when you save them, so cycles, dangling edges, and unsupported step
  types are rejected before a run can start.
- **Pass data between steps.** Template expressions like `{{ input.url }}` and
  `{{ steps.fetch.content }}` inject run inputs and upstream outputs into a
  step's config. If a reference can't be resolved, the step fails instead of
  silently sending an empty value.
- **Branch on model output.** A `router` step evaluates a value and picks one
  downstream path. The branches it didn't take are marked `SKIPPED` rather than
  left pending forever.
- **Run steps in parallel.** Steps whose dependencies are all complete are
  published at the same time, so independent branches run concurrently across
  workers.
- **Handle failures.** Retries happen at two layers (in-process at the LLM
  gateway, and durably through Kafka at the worker). Errors are classified as
  retryable or not. Steps that can't succeed go to a dead-letter topic, and a
  resume re-runs only the steps that failed.
- **Watch runs live.** The UI polls while a run is in progress and shows each
  node's status, attempts, latency, and token counts over the graph that
  produced them.

---

## What it looks like

<table>
<tr>
<td width="50%">

**The graph**

Nodes laid out by dependency and colored by step type. Click a node to inspect
its config, retry policy, and dependencies.

</td>
<td width="50%">

<img src="docs/screenshots/canvas.png" alt="A workflow on the canvas: a tool_call fanning out to two llm_call steps that fan back into a third">

</td>
</tr>
<tr>
<td width="50%">

**The trace**

Every step of a single run, shown over the graph version that executed it.
Status, attempts, latency, and tokens per node. Expand a step to see its output
or its earlier failed attempts.

</td>
<td width="50%">

<img src="docs/screenshots/trace.png" alt="A run trace: the graph coloured green by outcome above a list of steps with timings and token counts">

</td>
</tr>
<tr>
<td width="50%">

**Branching**

A router reads the model's answer and selects a path. The branch not taken is
recorded as `SKIPPED`, so the decision is visible in the trace.

</td>
<td width="50%">

<img src="docs/screenshots/router.png" alt="A routed run where the escalate branch succeeded and the acknowledge branch is marked SKIPPED">

</td>
</tr>
</table>

---

## Architecture

```mermaid
flowchart LR
    subgraph client ["client"]
        B["Browser"]
        N["Next.js<br/><i>App Router</i>"]
    end

    subgraph api ["control plane"]
        G["api-gateway<br/><i>GraphQL</i>"]
        O["orchestrator<br/><i>FastAPI</i>"]
    end

    subgraph workers ["workers · one image, one step type each"]
        LW["llm-worker"]
        TW["tool-worker"]
        RW["router-worker"]
    end

    LG["llm-gateway<br/><i>gRPC</i>"]
    K{{"Kafka"}}
    PG[("Postgres")]
    RD[("Redis")]

    B --> N
    N -->|"server-side proxy<br/>attaches the token"| G
    G -->|"reads"| PG
    G -->|"writes"| O
    O --> PG
    O -->|"publish by step type"| K

    K --> LW
    K --> TW
    K --> RW

    LW -->|"gRPC"| LG
    LG --> P["mock · ollama · gemini"]

    LW --> PG
    TW --> PG
    RW --> PG
    LW -.->|"locks, idempotency,<br/>fan-out state"| RD
```

How a run moves through the system:

1. The **Next.js** frontend sends requests through a server-side proxy that
   attaches the user's JWT.
2. The **api-gateway** (GraphQL, Strawberry) verifies the token, enforces
   ownership and per-user rate limits, and serves reads directly from Postgres.
   Writes are forwarded to the orchestrator.
3. The **orchestrator** (FastAPI) validates the graph, creates a run pinned to
   the current graph version, and uses a topological sort to publish the steps
   that are ready to run.
4. Each step type has its **own Kafka topic**. Workers consume only the topic
   for their type, so `tool_call` (cheap, IO-bound) and `llm_call` (slow,
   rate-limited) scale independently.
5. **Workers** execute the step, write results to Postgres, and publish
   downstream steps once all of their dependencies have completed. **Redis**
   handles distributed locks, idempotency keys, and fan-in state.
6. The **llm-gateway** exposes a single gRPC interface over every model
   provider (mock, Ollama, Gemini), so workers never deal with provider SDKs or
   provider-specific errors.

---

## Quickstart

Requires **Docker** and **Node 20+**. No API key is needed: the demos use a
mock provider by default.

```bash
git clone https://github.com/rogelio-9/ai-workflow-orchestrator.git
cd ai-workflow-orchestrator

make env              # writes .env with a generated JWT_SECRET
docker compose up -d  # starts 11 services (Postgres, Redis, Kafka, gateways, workers...)

make venvs            # per-service Python virtualenvs for tests and scripts
make seed USER_ID=11111111-1111-1111-1111-111111111111   # seeds demo workflows
make token USER_ID=11111111-1111-1111-1111-111111111111  # mints a JWT for that user
make web              # frontend at http://localhost:3000
```

Open http://localhost:3000, pick a demo, press **Run**, and click the run id to
watch the trace.

**Using real models.** Set `GEMINI_API_KEY` in `.env` and re-seed with
`make seed SEED_MODEL=gemini:gemini-flash-lite-latest USER_ID=…`. For fully
local inference, run [Ollama](https://ollama.com) on the host and use
`ollama:qwen2.5:0.5b`.

**Scaling workers.**

```bash
docker compose up -d --scale llm-worker=3 llm-worker
```

The three consumers join the same consumer group and split the topic's
partitions. The `parallel research` demo drops from about 90s to about 16s.

---

## Running on Kubernetes (optional)

The same system runs on a local k3s cluster (via k3d). The LLM and tool workers
are autoscaled by [KEDA](https://keda.sh) based on **Kafka consumer lag**
rather than CPU, since LLM workers spend most of their time waiting on network
calls and CPU stays low even when work is piling up.

```bash
brew install k3d kubectl
make env
make k8s-up        # creates the cluster, builds images, installs KEDA, applies manifests
make k8s-forward   # forwards the api-gateway to localhost:4000 (leave running)
make seed && make token && make web
```

Each topic has 3 partitions, so each worker type scales up to 3 replicas. Run
`make k8s-down` to delete the cluster.

---

## Performance

```bash
make loadtest USERS=20 DURATION=2m
```

[Locust](https://locust.io) drives the GraphQL API and measures **end-to-end
run latency**: from pressing Run to seeing a terminal status, across the
gateway, orchestrator, Kafka, the workers, and the llm-gateway.

With 20 concurrent users on the mock provider, a four-step workflow completes
end-to-end in about **200 ms at p50** and **390 ms at p99**, with zero
failures. Raw results are written to `loadtest/results/`.

---

## Testing

```bash
make test   # 249 tests across the orchestrator, workers, gateways, and frontend
```

Suites skip themselves when the services they depend on aren't running, and
they clean up the rows they write to the dev database.

---

## Limitations

- **No cloud deployment.** It runs on Docker Compose or a local k3s cluster.
  Postgres, Kafka, and Redis are single instances.
- **No OR-joins.** `depends_on` always means "all of these," so you can't merge
  two exclusive router branches back into one step.
- **No user accounts.** Requests carry a JWT that the gateway verifies; tokens
  are generated with `make token`.
- **Canvas layout isn't saved.** Nodes are positioned automatically on every
  render, so dragging is disabled.
- **Mock token counts are estimates** based on character count, not a real
  tokenizer.

---

## Project layout

```
services/orchestrator   graph validation, runs, publishing   FastAPI + SQLAlchemy + Alembic
services/api-gateway    GraphQL reads and mutations          Strawberry + DataLoader
services/llm-gateway    one gRPC interface over providers    grpcio + protobuf
services/workers        one image, three step types          confluent-kafka
frontend/               canvas, traces, live polling         Next.js + Apollo + React Flow
k8s/                    manifests and lag-based autoscaling  k3s + KEDA
loadtest/               end-to-end latency under load        Locust
shared/                 topic routing, templating            shared by services
demos/                  seeded example workflows
proto/                  gRPC contract for the llm-gateway
```
