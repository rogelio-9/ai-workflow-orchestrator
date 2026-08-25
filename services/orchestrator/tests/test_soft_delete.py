"""Deleting a workflow hides it without destroying what it did.

db.delete() raised ForeignKeyViolation for every workflow that had ever been
materialised into steps -- which is all of them, since creation writes them. So
the endpoint had returned 500 for its entire existence. Cascading would have
worked and taken the run history with it, which is the record the system is
for.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import SessionLocal
from app.main import app
from app.models import Run, Step, Workflow

client = TestClient(app)

DAG = {"nodes": [{"id": "a", "type": "llm_call", "config": {"model": "mock:echo"}}]}


def _create():
    response = client.post(
        "/workflows",
        json={
            "name": f"del-{uuid.uuid4().hex[:8]}",
            "created_by": str(uuid.uuid4()),
            "dag_json": DAG,
        },
    )
    assert response.status_code == 201
    return uuid.UUID(response.json()["id"])


def _run_it(workflow_id):
    """A completed run with a step result -- the FK that blocked hard delete."""
    with SessionLocal() as db:
        workflow = db.get(Workflow, workflow_id)
        run = Run(
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            status="COMPLETE",
            input_vars={},
        )
        db.add(run)
        db.flush()
        step = db.query(Step).filter(Step.workflow_id == workflow.id).first()
        db.execute(
            text(
                "INSERT INTO step_results (run_id, step_id, status, attempt) "
                "VALUES (:run, :step, 'SUCCESS', 1)"
            ),
            {"run": str(run.id), "step": str(step.id)},
        )
        db.commit()
        return run.id


def test_deleting_a_workflow_that_has_run_succeeds():
    workflow_id = _create()
    _run_it(workflow_id)
    assert client.delete(f"/workflows/{workflow_id}").status_code == 204


def test_a_deleted_workflow_is_gone_from_reads():
    workflow_id = _create()
    client.delete(f"/workflows/{workflow_id}")

    assert client.get(f"/workflows/{workflow_id}").status_code == 404
    listed = {row["id"] for row in client.get("/workflows").json()}
    assert str(workflow_id) not in listed


def test_the_run_history_survives_the_delete():
    workflow_id = _create()
    run_id = _run_it(workflow_id)
    client.delete(f"/workflows/{workflow_id}")

    # The whole reason for choosing a timestamp over a cascade: what the
    # workflow did, and what it cost, is still on disk.
    with SessionLocal() as db:
        surviving = db.execute(
            text("SELECT count(*) FROM step_results WHERE run_id = :run"),
            {"run": str(run_id)},
        ).scalar_one()
    assert surviving == 1


def test_a_deleted_workflow_cannot_be_run():
    workflow_id = _create()
    client.delete(f"/workflows/{workflow_id}")
    # Otherwise the run is created and published, spending worker time and LLM
    # budget on something the owner already threw away.
    response = client.post("/runs", json={"workflow_id": str(workflow_id), "input_vars": {}})
    assert response.status_code == 404


def test_a_deleted_workflow_cannot_be_edited():
    workflow_id = _create()
    client.delete(f"/workflows/{workflow_id}")
    response = client.patch(f"/workflows/{workflow_id}", json={"name": "back-from-the-dead"})
    assert response.status_code == 404


def test_deleting_twice_is_a_404_not_a_second_success():
    workflow_id = _create()
    assert client.delete(f"/workflows/{workflow_id}").status_code == 204
    # Deleted is indistinguishable from absent, which is the same answer the
    # read path gives.
    assert client.delete(f"/workflows/{workflow_id}").status_code == 404


def test_deleting_something_that_never_existed_is_a_404():
    assert client.delete(f"/workflows/{uuid.uuid4()}").status_code == 404
