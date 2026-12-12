import json
import logging
import os
import signal
import uuid
import redis
import time
from datetime import datetime, timezone

from confluent_kafka import Consumer, KafkaError, Producer
from sqlalchemy import create_engine, text

import grpc

import gateway_client
import tools
from routing import DLQ_TOPIC, UnroutableStep, topic_for
from router import RouteError, choose, skipped_closure
from templating import TemplateError, render_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("base_worker")

# Which step type this process owns. One image, one entrypoint, two services
# in compose -- the alternative is a second near-identical worker module that
# drifts from this one the first time either is edited.
STEP_TYPE = os.environ.get("WORKER_STEP_TYPE", "llm_call")
TOPIC = topic_for(STEP_TYPE)

# Per step type. Sharing a group across types would have them compete for the
# same partitions and rebalance each other for no reason -- they consume
# different topics and their work is unrelated.
CONSUMER_GROUP = os.environ.get("WORKER_GROUP", f"workflow-workers-{STEP_TYPE}")

MAX_ATTEMPTS = 3

LOCK_TTL_SECONDS = 60
# Upper bound on one wait for a contended lock. The wait sleeps on the poll
# thread, so it holds up the whole partition; short and repeated beats one
# 60s sleep that stalls every other run hashed to the same partition.
LOCK_WAIT_MAX_SECONDS = 5
PROCESSED_TTL_SECONDS = 60 * 60 * 24
STEPS_DONE_TTL_SECONDS = 60 * 60 * 24

# Forces named nodes to fail, for exercising the retry ladder and the DLQ
# against a real stack. Set FAIL_STEPS=node_a,node_b on a worker.
FAIL_STEPS = set(filter(None, os.environ.get("FAIL_STEPS", "").split(",")))

# The gateway already decided which failures a later attempt could survive.
# Retrying these burns the full backoff ladder to reach the same answer:
# a model that does not exist will not exist in eight seconds either.
TERMINAL_GRPC = {
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.NOT_FOUND,
}


# Compare-and-delete in one round trip. A lock that expired while this worker
# was still working can be taken by another; check-then-delete would then have
# the first worker release a lock it no longer owns, and two workers would run
# the same step concurrently. The token makes ownership checkable, and Lua is
# what makes checking and deleting a single operation.
_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class TerminalStepError(Exception):
    """A failure the worker itself can tell is not worth retrying.

    Terminality used to be readable only off a gRPC status, so a step that
    could never succeed -- an llm_call with no model, a step type nothing
    executes -- still burned the whole backoff ladder to reach the same answer.
    """

class MalformedMessage(Exception):
    """A message no number of retries will make readable.

    Raised before any lock, marker or attempt counter is touched: all of those
    are keyed on fields this message may not have.
    """


def parse_task(key: bytes | None, value: bytes | None) -> tuple[str, dict]:
    """Decode a task message into (run_id, payload), or raise MalformedMessage."""
    try:
        run_id = key.decode() if key is not None else ""
        payload = json.loads(value) if value is not None else None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MalformedMessage(f"undecodable: {exc}") from exc
    if not run_id:
        raise MalformedMessage("no run_id key")
    # Valid JSON is not enough: `[]` and `"x"` both parse, then fail on the
    # first .get() with an AttributeError that escapes the same way.
    if not isinstance(payload, dict):
        raise MalformedMessage(f"payload is {type(payload).__name__}, not an object")
    if not payload.get("node_id"):
        raise MalformedMessage("payload has no node_id")
    return run_id, payload


def poison_envelope(msg, reason: str) -> dict:
    """DLQ record for a message that could not be parsed.

    The raw value is kept, with undecodable bytes replaced, because whoever
    reads the DLQ needs to see what was actually sent to work out who sent it.
    """
    value = msg.value() or b""
    return {
        "failure_reason": "malformed message",
        "last_error": reason[:500],
        "raw_value": value[:4096].decode("utf-8", errors="replace"),
        "source": {
            "topic": msg.topic(),
            "partition": msg.partition(),
            "offset": msg.offset(),
        },
        "failed_at": datetime.now(timezone.utc).isoformat(),
    }


def _as_uuid(s: str) -> str | None:
    try:
        return str(uuid.UUID(s))
    except ValueError:
        return None


running = True


def _shutdown(signum, frame):
    global running
    running = False


def build_consumer() -> Consumer:
    return Consumer(
        {
            "bootstrap.servers": os.environ["KAFKA_BOOTSTRAP_SERVERS"],
            "group.id": CONSUMER_GROUP,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )


def release(client: redis.Redis, lock_key: str, token: str) -> bool:
    """Release a lock this worker still holds. Returns whether it did.

    False is not an error: it means the lock expired and somebody else has it,
    which is exactly the case a plain delete would have got wrong.
    """
    return bool(client.eval(_RELEASE_LOCK, 1, lock_key, token))


def lock_wait_seconds(client: redis.Redis, lock_key: str) -> float:
    """How long to wait before a contended step is worth looking at again.

    The lock's remaining TTL is the longest it can stay held: by then its
    holder has either finished (the processed marker is set) or died and let
    it expire. Waiting longer than that only delays recovery.
    """
    remaining_ms = client.pttl(lock_key)
    if remaining_ms < 0:
        # -2: released since our SET failed. Nothing to wait for.
        return 0.0
    return min(remaining_ms / 1000, LOCK_WAIT_MAX_SECONDS)


def requeue_payload(payload: dict) -> dict:
    """The copy of a contended task to put back on the topic.

    attempt is unchanged: losing a lock race is not a failure of the step, and
    counting it as one would walk a healthy step toward the DLQ.
    """
    return {**payload, "lock_waits": payload.get("lock_waits", 0) + 1}


def build_redis() -> redis.Redis:
    return redis.Redis.from_url(
        os.environ["REDIS_URL"], decode_responses=True
    )


def build_producer() -> Producer:
    return Producer(
        {
            "bootstrap.servers": os.environ["KAFKA_BOOTSTRAP_SERVERS"],
            "enable.idempotence": True,
        }
    )


def build_engine():
    return create_engine(os.environ["DATABASE_URL"])

def load_dag(engine, run_id: str) -> dict:
    """The graph this run started on, not the workflow's current one.

    workflows.dag_json is mutable -- an edit mid-run would otherwise change
    which steps this run thinks it has left to do. The join is on the version
    the run pinned at creation.
    """
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT v.dag_json FROM runs r "
                "JOIN workflow_versions v "
                "  ON v.workflow_id = r.workflow_id AND v.version = r.workflow_version "
                "WHERE r.id = :run_id"
            ),
            {"run_id": run_id},
        ).first()
    return row[0] if row else {}


def load_step_ids(engine, run_id: str) -> dict[str, str]:
    """node_id -> steps row uuid, at the version this run pinned."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT s.node_id, s.id
                FROM steps s
                JOIN runs r
                  ON r.workflow_id = s.workflow_id AND r.workflow_version = s.version
                WHERE r.id = :run_id
                """
            ),
            {"run_id": run_id},
        ).all()
    return {node_id: str(step_uuid) for node_id, step_uuid in rows}


def unblocked_steps(dag_json: dict, done: set[str]) -> list[dict]:
    """Nodes whose dependencies have all completed.

    The counterpart to the orchestrator's ready_steps, which returns only the
    roots -- together they cover the graph, and neither is a copy of the other.
    Root steps are published once at run creation, so re-publishing them here
    would duplicate the first wave every time any step completed.
    """
    return [
        n
        for n in dag_json.get("nodes", [])
        if n.get("depends_on")
        and n["id"] not in done
        and all(dep in done for dep in n["depends_on"])
    ]


def load_upstream_outputs(engine, run_id: str) -> dict[str, dict]:
    """node_id -> the output of its most recent successful attempt.

    Only successes: a template reading a failed step's output would render the
    error message into a prompt as though it were content.

    Ordered by time rather than attempt, for the same reason failed_nodes is --
    a user-initiated retry continues the count now, but rows written before
    that change restart at 1, so attempt is not monotonic across the table.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT DISTINCT ON (s.node_id) s.node_id, sr.output_json
                FROM step_results sr
                JOIN steps s ON s.id = sr.step_id
                WHERE sr.run_id = :run_id AND sr.status = 'SUCCESS'
                ORDER BY s.node_id, sr.created_at DESC
                """
            ),
            {"run_id": run_id},
        ).all()
    return {node_id: (output or {}) for node_id, output in rows}


def load_input_vars(engine, run_id: str) -> dict:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT input_vars FROM runs WHERE id = :run_id"),
            {"run_id": run_id},
        ).first()
    return (row[0] if row and row[0] else {})


def resolve_config(engine, payload: dict) -> dict:
    """Substitute {{ }} references in this step's config before it runs.

    Resolved here rather than at publish time: the values a step needs come
    from steps that had not finished when the message was written.
    """
    config = payload.get("config") or {}
    try:
        return render_config(
            config,
            inputs=load_input_vars(engine, payload["run_id"]),
            steps=load_upstream_outputs(engine, payload["run_id"]),
        )
    except TemplateError as exc:
        # Terminal: the reference will not resolve on a second attempt either,
        # and an unresolved variable is a prompt that produces a confident
        # wrong answer rather than an obvious failure.
        raise TerminalStepError(str(exc)) from None


def mark_running(engine, run_id: str) -> None:
    """Move a run from PENDING to RUNNING the first time a worker takes a step.

    Nothing set this before: a fresh run went PENDING straight to COMPLETE, so
    the API reported "pending" for a run whose steps were already finishing.
    Written here rather than at publish time because it should mean "a worker
    has it", not "a message was sent" -- with no worker consuming, PENDING is
    the truthful state.

    Guarded on the current status so a redelivery cannot walk a finished run
    backwards.
    """
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE runs SET status='RUNNING' WHERE id = :run_id AND status = 'PENDING'"),
            {"run_id": run_id},
        )


def write_step_result(engine, payload: dict, result: dict, status: str) -> None:
    """Record what this step produced.

    Raw text() rather than the ORM: the worker does not own the orchestrator's
    models, same call as the FAILED write and load_dag.
    """
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO step_results (
                    run_id, step_id, status, output_json, latency_ms,
                    prompt_tokens, completion_tokens, error_message, attempt
                ) VALUES (
                    :run_id, :step_id, :status, CAST(:output_json AS jsonb),
                    :latency_ms, :prompt_tokens, :completion_tokens,
                    :error_message, :attempt
                )
                """
            ),
            {
                "run_id": payload["run_id"],
                "step_id": payload["step_id"],
                "status": status,
                "output_json": json.dumps(result.get("output_json")),
                "latency_ms": result.get("latency_ms"),
                "prompt_tokens": result.get("prompt_tokens"),
                "completion_tokens": result.get("completion_tokens"),
                "error_message": result.get("error_message"),
                "attempt": payload.get("attempt", 1),
            },
        )


def execute_tool_step(payload: dict, config: dict) -> dict:
    """Run a tool_call.

    Tool failures are terminal: a 404, a blocked address or a non-text response
    will read the same way on a second attempt. Network faults surface as
    ToolError too, which does cost a genuine retry -- accepted for now, because
    misclassifying a permanent failure as retryable is the more expensive way
    to be wrong.
    """
    try:
        return tools.run_tool(config)
    except tools.ToolError as exc:
        raise TerminalStepError(str(exc)) from None


def execute_router_step(payload: dict, config: dict) -> dict:
    """Decide which branch continues.

    No network call and no model -- the value was already substituted from
    upstream results, so this is pure computation over what the run has
    produced so far.
    """
    value = config.get("value")
    if value is None:
        raise TerminalStepError(
            f"node_id={payload.get('node_id')} is a router with no config.value"
        )
    try:
        chosen = choose(config, str(value))
    except RouteError as exc:
        raise TerminalStepError(str(exc)) from None

    return {"output_json": {"chosen": chosen, "value": str(value)}}


def mark_skipped(engine, payload: dict, dag_json: dict, chosen: str,
                 step_ids: dict[str, str]) -> set[str]:
    """Record the branches this router did not take, and return their ids.

    Written as real step_results rather than left absent. A node that simply
    never appears is indistinguishable in a trace from one that was lost, and
    "2/5 steps ran" on a routed workflow should read as a decision rather than
    a defect.
    """
    skipped = skipped_closure(dag_json.get("nodes", []), chosen, payload["node_id"])

    for node_id in skipped:
        step_id = step_ids.get(node_id)
        if step_id is None:
            continue
        write_step_result(
            engine,
            {**payload, "node_id": node_id, "step_id": step_id, "attempt": 1},
            {"error_message": f"not taken: router chose {chosen!r}"},
            "SKIPPED",
        )
    return skipped


def execute_step(payload: dict, config: dict | None = None) -> dict:
    """Run the step and return what to persist.

    Raises rather than returning None for anything it cannot execute: the
    caller treats a returned value as success and fans out regardless.
    """
    node_id = payload.get("node_id")
    if node_id in FAIL_STEPS:
        raise RuntimeError(f"injected failure for node_id={node_id}")

    step_type = payload.get("step_type") or "llm_call"
    if step_type != STEP_TYPE:
        # Routing puts each type on its own topic, so this should be
        # unreachable. Kept because the failure it guards against is silent:
        # a message that no worker executes leaves the run hanging with
        # nothing in any log to explain it.
        raise TerminalStepError(
            f"step type {step_type!r} arrived at the {STEP_TYPE!r} worker"
        )

    # Rendered by the caller, which has the engine. Falls back to the raw
    # config so the pure-logic tests can call this without a database.
    config = payload.get("config") or {} if config is None else config

    if step_type == "tool_call":
        return execute_tool_step(payload, config)

    if step_type == "router":
        return execute_router_step(payload, config)

    model = config.get("model")
    if not model:
        # Terminal: a step with no model can never succeed, so surface it
        # rather than letting the retry ladder discover it three times.
        raise TerminalStepError(f"node_id={node_id} is an llm_call with no config.model")

    prompt = config.get("prompt_template", "")

    response = gateway_client.run_completion(
        run_id=payload["run_id"],
        step_id=payload["step_id"],
        model=model,
        prompt=prompt,
        config=config,
    )

    return {
        "output_json": {"completion": response.completion, "model": model},
        "latency_ms": response.latency_ms,
        "prompt_tokens": response.prompt_tokens,
        "completion_tokens": response.completion_tokens,
    }
    

def main() -> None:
    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    consumer = build_consumer()
    r = build_redis()
    producer = build_producer()
    engine = build_engine()
    consumer.subscribe([TOPIC])
    log.info("subscribed to %s as %s (step_type=%s)", TOPIC, CONSUMER_GROUP, STEP_TYPE)

    try:
        while running:
            # Returns None on timeout rather than blocking forever, so the
            # loop can notice a shutdown signal between polls.
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    continue
                log.error("consumer error: %s", msg.error())
                continue

            # An exception here used to escape the loop and kill the process.
            # The offset was never committed, so the restarted worker read the
            # same message and died again: one bad message stopped every run
            # on that partition. Parking it in the DLQ and committing moves on.
            try:
                run_id, payload = parse_task(msg.key(), msg.value())
            except MalformedMessage as exc:
                log.error("malformed message at %s[%s]@%s: %s",
                          msg.topic(), msg.partition(), msg.offset(), exc)
                producer.produce(
                    DLQ_TOPIC,
                    key=msg.key(),
                    value=json.dumps(poison_envelope(msg, str(exc))).encode(),
                )
                producer.flush()
                # If the key still names a run, that run is waiting on a step
                # that will never execute; fail it rather than leave it RUNNING.
                failed_run = _as_uuid(msg.key().decode("utf-8", "replace")) if msg.key() else None
                if failed_run:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE runs SET status='FAILED', ended_at=now() "
                                "WHERE id = :run_id AND status IN ('PENDING', 'RUNNING')"
                            ),
                            {"run_id": failed_run},
                        )
                consumer.commit(msg)
                continue

            # node_id is graph identity (locks, done-set, logs); step_id is the
            # steps row uuid that step_results must reference.
            node_id = payload["node_id"]
            step_id = payload.get("step_id")
            attempt = payload.get("attempt", 0)

            processed_key = f"processed:step:{run_id}:{node_id}"
            if r.exists(processed_key):
                log.info("node_id=%s already processed, skipping", node_id)
                consumer.commit(msg)
                continue

            if attempt > MAX_ATTEMPTS:
                log.error(
                    "node_id=%s exhausted %s attempts, routing to DLQ",
                    node_id, MAX_ATTEMPTS,
                )
                producer.produce(
                    DLQ_TOPIC,
                    key=msg.key(),
                    value=json.dumps(payload).encode(),
                )
                producer.flush()
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE runs SET status='FAILED', ended_at=now() "
                            "WHERE id = :run_id"
                        ),
                        {"run_id": run_id},
                    )
                consumer.commit(msg)
                continue

            lock_key = f"lock:step:{run_id}:{node_id}"
            token = str(uuid.uuid4())

            acquired = r.set(lock_key, token, nx=True, ex=LOCK_TTL_SECONDS)
            if not acquired:
                # Committing here used to drop the step. The holder is either
                # still working, or crashed mid-step with its offset
                # uncommitted, and this message is the rebalance redelivery. In
                # the second case nothing else will ever run the step, and the
                # run sits in RUNNING forever. Putting a copy back means it
                # returns to find the processed marker (holder finished), a
                # free lock (holder died, TTL expired), or the lock still held
                # (wait again). The lock's TTL bounds how many rounds that takes.
                wait = lock_wait_seconds(r, lock_key)
                requeued = requeue_payload(payload)
                log.info(
                    "node_id=%s locked, requeueing in %.1fs (lock_waits=%s)",
                    node_id, wait, requeued["lock_waits"],
                )
                time.sleep(wait)
                producer.produce(
                    TOPIC,
                    key=msg.key(),
                    value=json.dumps(requeued).encode(),
                )
                # Flushed before the commit: committing first and crashing
                # before delivery would lose the step the same way as before.
                producer.flush()
                consumer.commit(msg)
                continue

            retry_payload = None

            try:
                log.info(
                    "executing node_id=%s partition=%s offset=%s attempt=%s",
                    node_id,
                    msg.partition(),
                    msg.offset(),
                    attempt,
                )
                mark_running(engine, run_id)
                result = execute_step(payload, resolve_config(engine, payload))
                write_step_result(engine, payload, result, "SUCCESS")

                done_key = f"run:{run_id}:steps_done"
                r.sadd(done_key, node_id)

                if payload.get("step_type") == "router":
                    # Added to the done set, not merely recorded: unblocked_steps
                    # excludes what is done, so this is what stops the untaken
                    # branch being published, and what lets the completion check
                    # ever be satisfied on a graph that branches.
                    skipped = mark_skipped(
                        engine,
                        payload,
                        load_dag(engine, run_id),
                        result["output_json"]["chosen"],
                        load_step_ids(engine, run_id),
                    )
                    if skipped:
                        r.sadd(done_key, *skipped)
                        log.info("router chose %s, skipped %s",
                                 result["output_json"]["chosen"], sorted(skipped))
                r.expire(done_key, STEPS_DONE_TTL_SECONDS)
                done = set(r.smembers(done_key))

                dag_json = load_dag(engine, run_id)
                step_ids = load_step_ids(engine, run_id)
                published_at = datetime.now(timezone.utc).isoformat()
                for node in unblocked_steps(dag_json, done):
                    # Routed by the downstream node's type, not this worker's:
                    # an llm_call completing can unblock a tool_call, and it
                    # belongs on the tool topic.
                    target = topic_for(node.get("type"))
                    log.info("publishing unblocked node_id=%s to %s", node["id"], target)
                    producer.produce(
                        target,
                        key=msg.key(),
                        value=json.dumps(
                            {
                                "run_id": run_id,
                                "node_id": node["id"],
                                "step_id": step_ids[node["id"]],
                                "step_type": node.get("type"),
                                "attempt": 1,
                                "config": node.get("config", {}),
                                "input_vars": payload.get("input_vars", {}),
                                "published_at": published_at,
                            }
                        ).encode(),
                    )
                producer.flush()

                if {n["id"] for n in dag_json.get("nodes", [])} <= done:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE runs SET status='COMPLETE', ended_at=now() "
                                "WHERE id = :run_id"
                            ),
                            {"run_id": run_id},
                        )
                    log.info("run_id=%s complete", run_id)

                # Marker is set after fan-out, not before: a crash between the
                # two would otherwise leave the step marked done with its
                # downstream never published, stalling the run permanently.
                r.set(processed_key, "1", ex=PROCESSED_TTL_SECONDS)
                consumer.commit(msg)
            except Exception as exc:
                log.exception("node_id=%s failed on attempt=%s", node_id, attempt)

                if isinstance(exc, grpc.RpcError):
                    terminal = exc.code() in TERMINAL_GRPC
                    # The default repr is a multi-line dump; the trace viewer
                    # wants the status and the reason, not the transport frame.
                    reason = f"{exc.code().name}: {exc.details()}"
                else:
                    # The worker can reach this conclusion itself, not only by
                    # reading a gateway status code.
                    terminal = isinstance(exc, TerminalStepError)
                    reason = str(exc)
                write_step_result(
                    engine,
                    payload,
                    {"error_message": reason[:500]},
                    "FAILED" if terminal else "RETRYING",
                )

                if terminal:
                    # Straight to the DLQ: no attempt count will change the
                    # answer, so spending them only delays the failure.
                    label = (
                        exc.code().name if isinstance(exc, grpc.RpcError)
                        else type(exc).__name__
                    )
                    log.error("node_id=%s failed terminally (%s)", node_id, label)
                    producer.produce(
                        DLQ_TOPIC,
                        key=msg.key(),
                        value=json.dumps(
                            {
                                "original_message": payload,
                                "failure_reason": "terminal error",
                                "last_error": reason[:500],
                                "failed_at": datetime.now(timezone.utc).isoformat(),
                            }
                        ).encode(),
                    )
                    producer.flush()
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE runs SET status='FAILED', ended_at=now() "
                                "WHERE id = :run_id"
                            ),
                            {"run_id": run_id},
                        )
                    consumer.commit(msg)
                else:
                    retry_payload = {**payload, "attempt": attempt + 1}
            finally:
                # Released only if this worker still owns it -- see _RELEASE_LOCK.
                release(r, lock_key, token)

            # Republish only after the lock is released, or the redelivery lands
            # while this worker still holds it and gets dropped by the skip path.
            if retry_payload is not None:
                # Sleep-and-republish; Kafka has no delayed delivery. Bounded by
                # max.poll.interval.ms - longer backoffs need delay topics.
                time.sleep(2 ** attempt)
                producer.produce(
                    TOPIC,
                    key=msg.key(),
                    value=json.dumps(retry_payload).encode(),
                )
                producer.flush()
                consumer.commit(msg)
    finally:
        consumer.close()
        log.info("consumer closed")


if __name__ == "__main__":
    main()