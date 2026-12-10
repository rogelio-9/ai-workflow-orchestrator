"""Messages the worker cannot read must be parked, never crash the loop.

A parse error used to escape main(), kill the process before the offset was
committed, and leave the same message waiting for the restarted worker: one bad
record stopped every run on its partition, forever.
"""

import json

import pytest

from base_worker import MalformedMessage, parse_task, poison_envelope

RUN = "6f1c0b2e-8c7a-4d0e-9a51-3c2b1f0e9d8a"


def test_a_well_formed_task_parses():
    run_id, payload = parse_task(RUN.encode(), json.dumps({"node_id": "fetch"}).encode())
    assert run_id == RUN
    assert payload["node_id"] == "fetch"


@pytest.mark.parametrize(
    "key, value",
    [
        (RUN.encode(), b"{not json"),
        (RUN.encode(), b"\xff\xfe\x00"),
        # Valid JSON that is not an object: parses fine, then the first
        # payload.get() raises AttributeError, which escaped the same way.
        (RUN.encode(), b"[1, 2]"),
        (RUN.encode(), b'"fetch"'),
        (RUN.encode(), b"null"),
        (RUN.encode(), None),
        # Every lock, marker and done-set key is built from these two.
        (RUN.encode(), b'{"step_id": "x"}'),
        (None, b'{"node_id": "fetch"}'),
        (b"", b'{"node_id": "fetch"}'),
        (b"\xff", b'{"node_id": "fetch"}'),
    ],
)
def test_unreadable_messages_raise_malformed_not_something_else(key, value):
    with pytest.raises(MalformedMessage):
        parse_task(key, value)


class FakeMsg:
    def __init__(self, value):
        self._value = value

    def value(self):
        return self._value

    def topic(self):
        return "workflow.tasks.llm"

    def partition(self):
        return 2

    def offset(self):
        return 41


def test_the_dlq_record_keeps_what_was_sent_and_where_it_came_from():
    env = poison_envelope(FakeMsg(b'{"node_id": \xff'), "undecodable")
    # Whoever reads the DLQ needs the original bytes to find the producer.
    assert env["raw_value"].startswith('{"node_id": ')
    assert env["source"] == {"topic": "workflow.tasks.llm", "partition": 2, "offset": 41}
    assert env["failure_reason"] == "malformed message"
    json.dumps(env)


def test_the_dlq_record_is_bounded():
    env = poison_envelope(FakeMsg(b"x" * 100_000), "too big")
    assert len(env["raw_value"]) == 4096
