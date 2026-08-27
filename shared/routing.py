"""Which topic carries a step, and which worker owns it.

Shared because getting it wrong on one side is silent: the orchestrator would
publish to a topic nothing consumes, and the run would sit PENDING forever with
no error anywhere. Copied into both images the same way gen/ is -- see the
Dockerfiles.

A topic per step type rather than one topic and a consumer group per worker.
Both give each worker type every message it needs; the difference is what the
others do with the rest. With one shared topic every worker deserialises every
message and discards most of them, and each type needs its own group purely so
Kafka delivers the same message more than once. Routing at publish time means a
worker only ever receives work it can do, and the types scale independently --
tool calls are IO-bound and cheap, llm calls are slow and rate limited, and
they want different partition counts.
"""

LLM_TOPIC = "workflow.tasks.llm"
TOOL_TOPIC = "workflow.tasks.tool"
ROUTER_TOPIC = "workflow.tasks.router"
DLQ_TOPIC = "workflow.tasks.dlq"

DEFAULT_STEP_TYPE = "llm_call"

# Step type -> the topic its work is published to.
TOPIC_FOR_STEP_TYPE = {
    "llm_call": LLM_TOPIC,
    "tool_call": TOOL_TOPIC,
    "router": ROUTER_TOPIC,
}


class UnroutableStep(Exception):
    """No worker owns this step type.

    Raised at publish time rather than discovered at consume time. A step
    published nowhere never fails -- it simply never runs, and the run hangs
    with nothing in any log to explain it.
    """


def topic_for(step_type: str | None) -> str:
    """The topic a step of this type belongs on."""
    resolved = step_type or DEFAULT_STEP_TYPE
    try:
        return TOPIC_FOR_STEP_TYPE[resolved]
    except KeyError:
        raise UnroutableStep(
            f"no worker owns step type {resolved!r}; "
            f"known types: {sorted(TOPIC_FOR_STEP_TYPE)}"
        ) from None


def known_step_types() -> list[str]:
    return sorted(TOPIC_FOR_STEP_TYPE)
