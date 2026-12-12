"""A task that finds its step locked must come back, not be dropped.

The bug: a worker crashes mid-step holding the lock. Its offset was never
committed, so the rebalance hands the message to another worker inside the
lock's 60s TTL. That worker saw the lock, logged "already locked, skipping" and
committed. Nobody ever ran the step again, and the run stayed RUNNING forever.
"""

import uuid

import pytest
import redis as redis_lib

from base_worker import LOCK_WAIT_MAX_SECONDS, lock_wait_seconds, requeue_payload


@pytest.fixture
def client():
    c = redis_lib.Redis.from_url("redis://localhost:6379", decode_responses=True)
    try:
        c.ping()
    except redis_lib.RedisError:
        pytest.skip("redis not running")
    return c


@pytest.fixture
def lock_key():
    return f"test:lock:{uuid.uuid4().hex[:10]}"


def test_a_requeued_task_keeps_its_attempt():
    # Losing a lock race is not a failed attempt; counting it as one would
    # push a healthy step toward the DLQ.
    copy = requeue_payload({"node_id": "fetch", "attempt": 2})
    assert copy["attempt"] == 2
    assert copy["node_id"] == "fetch"


def test_lock_waits_counts_up_across_requeues():
    once = requeue_payload({"node_id": "fetch", "attempt": 1})
    twice = requeue_payload(once)
    assert once["lock_waits"] == 1
    assert twice["lock_waits"] == 2


def test_requeue_does_not_mutate_the_original():
    original = {"node_id": "fetch", "attempt": 1}
    requeue_payload(original)
    assert "lock_waits" not in original


def test_a_lock_with_a_long_ttl_waits_only_the_cap(client, lock_key):
    # A crashed holder's lock can have most of its 60s left. Sleeping all of it
    # on the poll thread would stall every other run on the partition.
    client.set(lock_key, "crashed-holder", ex=60)
    assert lock_wait_seconds(client, lock_key) == LOCK_WAIT_MAX_SECONDS


def test_a_lock_about_to_expire_waits_only_what_is_left(client, lock_key):
    client.set(lock_key, "crashed-holder", px=1500)
    wait = lock_wait_seconds(client, lock_key)
    assert 0 < wait <= 1.5


def test_a_lock_that_is_already_gone_does_not_wait(client, lock_key):
    # Released between our failed SET and the TTL check.
    assert lock_wait_seconds(client, lock_key) == 0.0
