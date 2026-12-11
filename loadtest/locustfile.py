"""Load test: how long does a run take, end to end, when many users are running?

The number that matters is not how fast runWorkflow returns -- that only
measures a Postgres insert and a Kafka publish. It is how long a user waits
between pressing Run and seeing COMPLETE, which crosses every hop: gateway,
orchestrator, Kafka, three worker hand-offs, the llm-gateway over gRPC, and the
polling the frontend does. So each run is reported twice:

    runWorkflow        the mutation's own latency
    run end-to-end     Run pressed -> terminal status observed

Each virtual user is a separate account with its own workflow, the way real
traffic would be. That matters because the gateway rate-limits writes per user
(30/min): a test that pushed everything through one token would mostly measure
the limiter. Users are paced at one run every PACING_SECONDS, which keeps each
of them under that limit, so the offered load is USERS / PACING_SECONDS runs/s.

The graph is a diamond of llm_call steps on mock:echo. No tool_call: an
http_fetch would make the result depend on example.com's latency, and this is
measuring the orchestrator, not someone else's server.

    make loadtest USERS=20 DURATION=2m
"""

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from jose import jwt
from locust import HttpUser, constant_pacing, events, task

PACING_SECONDS = float(os.environ.get("PACING_SECONDS", "2.5"))
RUN_TIMEOUT_SECONDS = float(os.environ.get("RUN_TIMEOUT_SECONDS", "60"))
# Finer than the frontend's 1s for a young run (frontend/lib/polling.ts): at
# 1s the measured latency would mostly be the poll interval rounding upwards.
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "0.25"))
MODEL = os.environ.get("LOADTEST_MODEL", "mock:echo")

TERMINAL = {"COMPLETE", "FAILED"}

DIAMOND = {
    "nodes": [
        {"id": "plan", "type": "llm_call",
         "config": {"model": MODEL, "prompt_template": "Plan: {{ input.topic }}"}},
        {"id": "left", "type": "llm_call", "depends_on": ["plan"],
         "config": {"model": MODEL, "prompt_template": "Pros of {{ steps.plan.completion }}"}},
        {"id": "right", "type": "llm_call", "depends_on": ["plan"],
         "config": {"model": MODEL, "prompt_template": "Cons of {{ steps.plan.completion }}"}},
        {"id": "join", "type": "llm_call", "depends_on": ["left", "right"],
         "config": {"model": MODEL,
                    "prompt_template": "{{ steps.left.completion }} / {{ steps.right.completion }}"}},
    ]
}

CREATE = """
mutation ($name: String!, $dag: JSON!) { createWorkflow(name: $name, dagJson: $dag) { id } }
"""
RUN = """
mutation ($id: UUID!, $vars: JSON) { runWorkflow(workflowId: $id, inputVars: $vars) { id status } }
"""
STATUS = "query ($id: UUID!) { run(id: $id) { status } }"
DELETE = "mutation ($id: UUID!) { deleteWorkflow(id: $id) }"


def mint(subject: str) -> str:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise SystemExit("JWT_SECRET is not set (make loadtest reads it from .env)")
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": subject, "iat": now, "exp": now + timedelta(hours=2)},
        secret,
        algorithm="HS256",
    )


class RunUser(HttpUser):
    wait_time = constant_pacing(PACING_SECONDS)

    def on_start(self):
        self.client.headers["authorization"] = f"Bearer {mint(str(uuid.uuid4()))}"
        data = self.gql("createWorkflow", CREATE,
                        {"name": f"loadtest-{uuid.uuid4().hex[:8]}", "dag": DIAMOND})
        self.workflow_id = data["createWorkflow"]["id"] if data else None

    def on_stop(self):
        # Soft delete: the runs stay queryable for inspection, the workflow
        # list does not fill up with hundreds of loadtest entries.
        if self.workflow_id:
            self.gql("deleteWorkflow", DELETE, {"id": self.workflow_id})

    # Variables as a dict, not **kwargs: createWorkflow has a variable called
    # `name`, which collides with any keyword the method itself takes.
    def gql(self, label: str, query: str, variables: dict) -> dict | None:
        with self.client.post(
            "/graphql",
            json={"query": query, "variables": variables},
            name=label,
            catch_response=True,
        ) as response:
            # GraphQL reports errors with a 200, so a status-code check alone
            # would count every rejected mutation as a success.
            try:
                body = response.json()
            except ValueError:
                response.failure(f"non-JSON response ({response.status_code})")
                return None
            if response.status_code != 200 or body.get("errors"):
                message = (body.get("errors") or [{}])[0].get("message", response.status_code)
                response.failure(str(message)[:200])
                return None
            response.success()
            return body["data"]

    @task
    def run_to_completion(self):
        if not self.workflow_id:
            return

        started = time.perf_counter()
        data = self.gql("runWorkflow", RUN, {"id": self.workflow_id, "vars": {"topic": "load"}})
        if not data:
            return
        run_id = data["runWorkflow"]["id"]

        status = None
        while time.perf_counter() - started < RUN_TIMEOUT_SECONDS:
            time.sleep(POLL_SECONDS)
            polled = self.gql("poll run", STATUS, {"id": run_id})
            status = polled and polled["run"] and polled["run"]["status"]
            if status in TERMINAL:
                break

        elapsed_ms = (time.perf_counter() - started) * 1000
        exception = None
        if status == "FAILED":
            exception = RuntimeError(f"run {run_id} FAILED")
        elif status not in TERMINAL:
            exception = TimeoutError(f"run {run_id} still {status} after {RUN_TIMEOUT_SECONDS}s")

        # Fired by hand because no single HTTP request spans it. The poll
        # interval puts a floor of up to POLL_SECONDS on its resolution.
        events.request.fire(
            request_type="RUN",
            name="run end-to-end",
            response_time=elapsed_ms,
            response_length=0,
            exception=exception,
            context={},
        )
