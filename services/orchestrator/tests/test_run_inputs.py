"""A run gets its inputs from the graph's defaults, overlaid by the caller's.

The frontend's Run button sends no input_vars, and every demo reads
{{ input.* }}. So every demo, run from the UI, failed on its first step with
"this run has no input variable 'url'". The values were in the demo files, but
the seeder dropped them, and there was nowhere on a workflow to keep them.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.dag_parser import (
    InvalidInputs,
    MissingInputs,
    required_inputs,
    resolve_inputs,
    validate,
)
from app.db import SessionLocal
from app.models import Run

FETCH = {
    "inputs": {"url": "https://example.com", "lang": "en"},
    "nodes": [
        {"id": "fetch", "type": "tool_call",
         "config": {"tool": "http_fetch", "url": "{{ input.url }}"}},
        {"id": "sum", "type": "llm_call", "depends_on": ["fetch"],
         "config": {"model": "mock:echo",
                    "prompt_template": "In {{ input.lang }}: {{ steps.fetch.content }}"}},
    ],
}


def test_defaults_apply_when_nothing_is_passed():
    assert resolve_inputs(FETCH, None) == {"url": "https://example.com", "lang": "en"}


def test_what_the_caller_passes_wins_key_by_key():
    resolved = resolve_inputs(FETCH, {"url": "https://other.test"})
    assert resolved == {"url": "https://other.test", "lang": "en"}


def test_a_missing_input_is_named_before_the_run_exists():
    no_defaults = {**FETCH, "inputs": {}}
    with pytest.raises(MissingInputs) as exc:
        resolve_inputs(no_defaults, {"lang": "en"})
    assert "{{ input.url }}" in str(exc.value)


def test_required_inputs_reads_every_step_but_not_step_references():
    assert required_inputs(FETCH) == {"url", "lang"}


def test_inputs_must_be_an_object():
    with pytest.raises(InvalidInputs):
        validate({**FETCH, "inputs": ["url"]})


@pytest.fixture
def no_kafka(monkeypatch):
    published = []
    monkeypatch.setattr(main, "publish_step", published.append)
    monkeypatch.setattr(main, "flush", _noop)
    return published


def _noop():
    return None


def _workflow(client, dag):
    response = client.post(
        "/workflows",
        json={"name": f"inputs-{uuid.uuid4().hex[:8]}", "created_by": str(uuid.uuid4()),
              "dag_json": dag},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_a_run_started_with_no_inputs_stores_and_publishes_the_defaults(no_kafka):
    client = TestClient(main.app)
    response = client.post("/runs", json={"workflow_id": _workflow(client, FETCH)})
    assert response.status_code == 201, response.text

    with SessionLocal() as db:
        run = db.get(Run, uuid.UUID(response.json()["id"]))
        # Stored on the run, so the trace and a retry see the values used.
        assert run.input_vars == {"url": "https://example.com", "lang": "en"}
    assert no_kafka[0]["input_vars"] == {"url": "https://example.com", "lang": "en"}


def test_a_run_that_cannot_resolve_its_inputs_is_refused(no_kafka):
    client = TestClient(main.app)
    workflow_id = _workflow(client, {**FETCH, "inputs": {}})
    response = client.post("/runs", json={"workflow_id": workflow_id})
    assert response.status_code == 400
    assert "input.url" in response.json()["detail"]
    # Refused, not created and failed: nothing reached Kafka.
    assert no_kafka == []
