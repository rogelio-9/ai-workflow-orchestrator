"""A run should say RUNNING while it is running.

Nothing wrote that status before: a fresh run went PENDING straight to
COMPLETE, so the API reported "pending" for a run whose steps were already
finishing. Only the retry path ever set RUNNING, which meant the state existed
in the schema and was unreachable on the normal path.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from base_worker import mark_running


@pytest.fixture
def engine():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set")
    try:
        eng = create_engine(url)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        pytest.skip("postgres not running")
    return eng


@pytest.fixture
def make_run(engine):
    def _make(status: str) -> str:
        with engine.begin() as conn:
            workflow_id = conn.execute(
                text(
                    """
                    INSERT INTO workflows (name, created_by, dag_json)
                    VALUES (:name, :owner, '{"nodes": []}') RETURNING id
                    """
                ),
                {"name": f"mark-{uuid.uuid4().hex[:6]}", "owner": str(uuid.uuid4())},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO workflow_versions (workflow_id, version, dag_json) "
                    "VALUES (:wf, 1, '{\"nodes\": []}')"
                ),
                {"wf": str(workflow_id)},
            )
            return str(
                conn.execute(
                    text(
                        "INSERT INTO runs (workflow_id, workflow_version, status) "
                        "VALUES (:wf, 1, :status) RETURNING id"
                    ),
                    {"wf": str(workflow_id), "status": status},
                ).scalar_one()
            )

    return _make


def status_of(engine, run_id: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT status FROM runs WHERE id = :id"), {"id": run_id}
        ).scalar_one()


def test_a_pending_run_becomes_running(engine, make_run):
    run_id = make_run("PENDING")
    mark_running(engine, run_id)
    assert status_of(engine, run_id) == "RUNNING"


def test_a_finished_run_is_not_walked_backwards(engine, make_run):
    # Kafka is at-least-once, so a redelivery after the run completed is
    # ordinary. Without the status guard it would reopen a finished run.
    for terminal in ("COMPLETE", "FAILED"):
        run_id = make_run(terminal)
        mark_running(engine, run_id)
        assert status_of(engine, run_id) == terminal


def test_marking_twice_is_harmless(engine, make_run):
    run_id = make_run("PENDING")
    mark_running(engine, run_id)
    mark_running(engine, run_id)
    assert status_of(engine, run_id) == "RUNNING"
