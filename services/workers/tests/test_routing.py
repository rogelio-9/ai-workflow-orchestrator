"""Topic routing, shared by the orchestrator and the workers.

The failure this guards against is silent rather than loud: a step published
to a topic nothing consumes produces no error anywhere. The run simply stays
PENDING, and the only evidence is its absence.
"""

import pytest

from routing import (
    LLM_TOPIC,
    ROUTER_TOPIC,
    TOOL_TOPIC,
    UnroutableStep,
    known_step_types,
    topic_for,
)


def test_each_step_type_has_its_own_topic():
    assert topic_for("llm_call") == LLM_TOPIC
    assert topic_for("tool_call") == TOOL_TOPIC
    assert topic_for("router") == ROUTER_TOPIC
    # Separate topics are the point: a worker should only ever receive work it
    # can actually do.
    assert len({LLM_TOPIC, TOOL_TOPIC, ROUTER_TOPIC}) == 3


def test_a_missing_type_defaults_to_llm_call():
    # dag_json has always allowed omitting `type`, and sync_steps defaults it
    # the same way. Routing must agree, or those nodes go nowhere.
    assert topic_for(None) == LLM_TOPIC
    assert topic_for("") == LLM_TOPIC


@pytest.mark.parametrize("step_type", ["transform", "webhook", "notify", "LLM_CALL"])
def test_an_unowned_step_type_is_refused_at_publish_time(step_type):
    # Loudly, and before the message is sent. Publishing it somewhere plausible
    # would leave the run hanging with nothing to explain why.
    with pytest.raises(UnroutableStep) as exc:
        topic_for(step_type)
    assert step_type in str(exc.value)


def test_the_error_names_the_types_that_do_work():
    # A caller reading this in an API response needs to know what to use
    # instead, not merely that they were wrong.
    with pytest.raises(UnroutableStep) as exc:
        topic_for("transform")
    for known in known_step_types():
        assert known in str(exc.value)


def test_every_known_type_routes():
    # Guards the pairing: adding a type to the map without a worker, or a
    # worker without the map entry, is the way this breaks.
    for step_type in known_step_types():
        assert topic_for(step_type)
