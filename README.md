# AI Workflow Orchestrator

Build a multi-step LLM workflow as a graph, run it, and see exactly what each
step did — what it was sent, what it returned, how long it took, what it cost,
and which attempt finally worked.

Steps run as independent workers consuming from Kafka, so a workflow is a
distributed job rather than a loop in one process. Every run is pinned to an
immutable snapshot of the graph it executed, so editing a workflow never
rewrites the history of what already ran.

![status](https://img.shields.io/badge/tests-241%20passing-2f9e44)
![python](https://img.shields.io/badge/python-3.12-3776ab)
![typescript](https://img.shields.io/badge/typescript-5-3178c6)

---

## What it does

- **Compose a graph.** Nodes are `llm_call`, `tool_call`, or `router`, wired by
  `depends_on`. Cycles, dangling edges and unrunnable step types are rejected
  when you save, not when you run.
- **Pass values between steps.** `{{ input.url }}` and
  `{{ steps.fetch.content }}` substitute run inputs and upstream outputs into
  any string in a step's config.
- **Branch on a model's answer.** A `router` reads a value and picks one
  downstream path; the branches not taken are marked `SKIPPED` rather than left
  pending forever.
- **Watch it happen.** Runs poll while in flight and stop when they finish. The
  trace shows each node's status, retries, latency and token usage over the
  graph that produced them.
- **Fail usefully.** Retries at two layers, a status taxonomy that decides what
  is worth retrying, a dead-letter topic for what is not, and a resume that
  restarts only the steps that failed.

---

## What it looks like

<table>
<tr>
<td width="50%">

**The graph**

Nodes laid out by dependency, coloured by step type. Click one to inspect its
configuration, retry policy, and what it depends on.

</td>
<td width="50%">

<img src="docs/screenshots/canvas.png" alt="A workflow on the canvas: a tool_call fanning out to two llm_call steps that fan back into a third">

</td>
</tr>
<tr>
<td width="50%">

**The trace**

Every step of one run, over the graph that actually executed it. Status,
attempts, latency and tokens per node; expand a step for its output, or its
earlier attempts if it was retried.

</td>
<td width="50%">

<img src="docs/screenshots/trace.png" alt="A run trace: the graph coloured green by outcome above a list of steps with timings and token counts">

</td>
</tr>
<tr>
<td width="50%">

**Branching**

A router reads a model's answer and picks a path. The branch not taken is
marked `SKIPPED` — a decision, recorded, rather than a step that silently never
ran.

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

**Why the pieces are split this way**

| service | responsibility | why separate |
|---|---|---|
| `orchestrator` | validates graphs, creates runs, publishes work | one place owns the invariants; the gateway never reimplements them |
| `api-gateway` | GraphQL reads, ownership, rate limiting | reads join Postgres directly; a fan-out of HTTP calls would undo the point of GraphQL |
| `llm-gateway` | one gRPC surface over every provider | workers never learn a provider's SDK, retries, or error shapes |
| `llm/tool/router-worker` | execute one step type each | one image, `WORKER_STEP_TYPE` picks the topic; they scale independently |

Each step type has its own Kafka topic. A worker only ever receives work it can
actually do, and `tool_call` (IO-bound, cheap) scales separately from
`llm_call` (slow, rate limited).

---

## Quickstart

Requires Docker and Node 20+. No API key needed — the demos run on a mock
provider by default.

```bash
git clone <this repo> && cd ai-workflow-orchestrator

make env                      # writes .env with a generated JWT_SECRET
docker compose up -d          # 11 services; kafka-init exits once topics exist

make venvs                    # per-service virtualenvs, for tests and scripts
make seed USER_ID=11111111-1111-1111-1111-111111111111
make token USER_ID=11111111-1111-1111-1111-111111111111
make web                      # http://localhost:3000
```

Open http://localhost:3000, pick a demo, press **Run**, and click the run id to
watch the trace.

**Using real models.** Set `GEMINI_API_KEY` in `.env` and re-seed with
`make seed SEED_MODEL=gemini:gemini-flash-lite-latest USER_ID=…`. For fully
local inference, run [Ollama](https://ollama.com) on the host and use
`ollama:qwen2.5:0.5b`.

**Scaling a worker:**

```bash
docker compose up -d --scale llm-worker=3 llm-worker
```

Three consumers join the group and split the partitions. The `parallel
research` demo goes from ~90s to ~16s.

---

## Running on Kubernetes

The same system on a local k3s cluster, with the llm and tool workers
autoscaled on Kafka consumer lag.

```bash
brew install k3d kubectl      # k3d runs k3s inside Docker
make env                      # if you have not already
make k8s-up                   # cluster, images, KEDA, manifests; waits for ready
make k8s-forward              # api-gateway on localhost:4000 (leave running)
make seed && make token && make web
```

Everything that talked to compose on `localhost:4000` now talks to the cluster.
`make k8s-down` deletes it.

**Why lag and not CPU.** An llm worker spends its life blocked on a gRPC call.
CPU stays near zero while thousands of steps queue behind it, so a CPU-based
autoscaler never fires. Consumer lag (published but not yet committed) is the
queue a user is actually waiting in. Kubernetes' HPA cannot read Kafka, so
[KEDA](https://keda.sh) reads the lag and feeds it to an HPA it creates:
`desired = ceil(lag / lagThreshold)`.

**Why the ceiling is 3.** Each topic has 3 partitions, and Kafka gives a
partition to at most one consumer in a group. A fourth replica would join,
trigger a rebalance that pauses everyone, and then hold nothing. Past three
the fix is more partitions, not more pods. A test pins `maxReplicaCount` to
the partition count so the two cannot drift apart.

**Watching it scale.** In one terminal `make k8s-watch` prints lag, the HPA's
desired count and ready replicas every five seconds. In another,
`make loadtest USERS=30 TARGET=k3d`. The mock provider is given a one-second
latency in the cluster's config (`k8s/10-config.yaml`), because an instant mock
drains any backlog before the autoscaler's next poll and nothing would ever
scale.

| manifest | what it is | the decision in it |
|---|---|---|
| `20-23` | Postgres, Redis, Zookeeper, Kafka | single instances, like compose; `enableServiceLinks: false` on Kafka, or Kubernetes injects a `KAFKA_PORT` the image refuses to start with |
| `24-kafka-topics` | the topic Job | idempotent, retries until the broker answers |
| `30-orchestrator` | API + migrations | migrations in an init container, so a failed one shows as `Init:Error` |
| `31-llm-gateway` | gRPC gateway | native `grpc:` probes against the health service |
| `40-workers` | three Deployments, one image | no probes: a stuck consumer shows up as lag, which is what is watched |
| `50-autoscaling` | KEDA ScaledObjects | scale up fast, scale down one pod per 30s, since every change is a rebalance |

---

## Load testing

```bash
make loadtest USERS=20 DURATION=2m
```

[Locust](https://locust.io) drives the GraphQL API headless and prints a
markdown table. The number that matters is **run end-to-end**: Run pressed to
a terminal status observed, across the gateway, orchestrator, Kafka, three
worker hand-offs and the llm-gateway. The mutation's own latency is reported
next to it, mainly to show how little of the wait it accounts for.

Each virtual user is its own account with its own workflow, a four-step
diamond on `mock:echo`. That matters because writes are rate-limited per user
(30/min). Pushing everything through one token would mostly measure the
limiter. Users are paced at one run per 2.5s, so offered load is
`USERS / 2.5` runs per second. Raw CSVs land in `loadtest/results/`.

---

## The parts worth reading

**Copy-on-write versioning** — `services/orchestrator/app/steps.py`
Editing a workflow used to fail with a foreign key violation, because
`step_results` pointed at the `steps` rows an edit would delete. Postgres was
right to refuse. Now an edit writes a *new* set of step rows at a new version
and snapshots the graph; every run pins the version it started on. A trace from
six months ago still renders against the graph that produced it, not the one
the workflow has since become.

**Two retry ladders** — `services/llm-gateway/app/retry.py`, `services/workers/base_worker.py`
The gateway retries in-process on a sub-second backoff for transient provider
faults. The worker retries durably through Kafka for anything that survives
that. They are bounded by deadline propagation, so the inner ladder never
sleeps past the caller's deadline.

**The error taxonomy is a retry contract** — `services/llm-gateway/app/providers/base.py`
Provider failures map to gRPC status codes that tell the worker whether another
attempt could possibly help. `INVALID_ARGUMENT` and `NOT_FOUND` short-circuit
straight to the dead-letter topic: a model that does not exist will not exist
in eight seconds either.

**Ownership is enforced at the gateway, on writes as well as reads**
`services/api-gateway/app/mutations.py`
The orchestrator has no authentication — it trusts whatever reaches it. That
makes the gateway the only boundary, and it applies to mutations too: a caller
who cannot read a workflow must not be able to run it, because running it
spends the owner's budget. Refusals say "not found" for both "absent" and "not
yours", so the error cannot be used to probe which ids exist.

**The tool worker refuses to be an SSRF gadget** — `services/workers/tools.py`
The URL comes from user-supplied graph JSON. Addresses are checked after DNS
resolution, not against the hostname string, and again after redirects — a
hostname that resolves to `127.0.0.1` and a redirect to the cloud metadata
endpoint are both things a string blocklist waves through.

**Unresolved template references fail the step** — `shared/templating.py`
An empty substitution produces a prompt that still reads sensibly and an answer
that is confidently wrong, with nothing in the trace to explain it. Failing is
the only version a user can debug.

---

## Testing

```bash
make test     # 241 tests across five suites
```

| suite | count | covers |
|---|---|---|
| orchestrator | 54 | graph validation, versioning, retries, soft delete, demos |
| workers | 83 | routing, templating, branch selection, SSRF, malformed messages, k8s manifest drift |
| api-gateway | 37 | ownership on reads and writes, DataLoader batching, rate limits |
| llm-gateway | 20 | provider taxonomy, retry ladder, deadlines |
| frontend | 47 | layout, trace folding, polling intervals, run durations |

Roughly 3,100 lines of tests against 5,300 lines of application code. Suites
skip themselves when their dependencies are not running, so a partial stack
gives a usable signal instead of a wall of connection errors. They run against
the dev database and delete what they wrote when they finish
(`KEEP_TEST_DATA=1` to keep it).

---

## What is not here

Being explicit, since the shape of the project invites the assumption:

- **No cloud deployment.** It runs under Docker Compose or on a local k3s
  cluster. The cluster's Postgres, Kafka and Redis are single in-cluster
  instances; production would use managed services and keep only the
  application Deployments.
- **No OR-join.** `depends_on` is AND, so a node fed by two exclusive router
  branches is unreachable and is marked `SKIPPED`. Branch-and-merge diamonds
  are not expressible.
- **No login.** Requests carry a JWT the gateway verifies; minting one is a
  `make token` away. There is no user store.
- **Node positions are not persisted.** The canvas is laid out by dagre on
  every render, so dragging is disabled rather than silently discarded.
- **Token counts from the mock provider are a character heuristic**, not a real
  tokenizer. They exist so the trace has a number to show; do not read them as
  cost estimates.

---

## Layout

```
services/orchestrator   graph validation, runs, publishing   FastAPI + SQLAlchemy + Alembic
services/api-gateway    GraphQL reads and mutations          Strawberry + DataLoader
services/llm-gateway    one gRPC surface over providers      grpcio + protobuf
services/workers        one image, three step types          confluent-kafka
k8s/                    manifests and lag-based autoscaling  k3s + KEDA
loadtest/               end-to-end latency under load        Locust
shared/                 topic routing, templating, routes    imported by both sides
frontend/               canvas, traces, live polling         Next.js + Apollo + React Flow
demos/                  seeded example workflows
proto/                  the gateway contract
```
