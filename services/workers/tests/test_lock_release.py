"""Releasing a lock only if this worker still holds it.

The race: a lock expires while the holder is still working, another worker
takes it, and the first one finishes and deletes the key. The second worker now
believes it holds a lock that is gone, and a third can take it — two workers
running the same step at once, which is the thing the lock exists to prevent.

Check-then-delete cannot fix this from the client side, because the check and
the delete are two round trips with a window between them.
"""

import uuid

import pytest
import redis as redis_lib

from base_worker import release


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


def test_the_owner_releases_its_own_lock(client, lock_key):
    token = uuid.uuid4().hex
    client.set(lock_key, token)
    assert release(client, lock_key, token) is True
    assert client.get(lock_key) is None


def test_a_stale_owner_does_not_release_somebody_elses_lock(client, lock_key):
    # The lock expired and was re-taken while the first worker was still
    # working. A plain delete here would hand the step to a third worker.
    client.set(lock_key, "the-new-owner")
    assert release(client, lock_key, "the-expired-owner") is False
    assert client.get(lock_key) == "the-new-owner"


def test_releasing_an_absent_lock_is_not_an_error(client, lock_key):
    # Ordinary: the lock's TTL elapsed and nobody took it. False, not a raise.
    assert release(client, lock_key, uuid.uuid4().hex) is False


def test_releasing_twice_is_harmless(client, lock_key):
    token = uuid.uuid4().hex
    client.set(lock_key, token)
    assert release(client, lock_key, token) is True
    assert release(client, lock_key, token) is False
