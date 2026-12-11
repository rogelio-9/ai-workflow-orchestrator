import uuid

from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Workflow, Run, Step
from app.schemas import WorkflowCreate, WorkflowRead, WorkflowUpdate, RunCreate, RunRead
from app.dag_parser import (
    InvalidDag, MissingInputs, ready_steps, resolve_inputs, topological_sort,
)
from app.kafka_producer import flush, publish_step
from app.steps import sync_steps
from app.retry_run import retry_run


app = FastAPI(title="Orchestrator")

@app.post("/workflows", response_model=WorkflowRead, status_code=status.HTTP_201_CREATED)
def create_workflow(payload: WorkflowCreate, db: Session = Depends(get_db)):
    workflow = Workflow(**payload.model_dump())
    db.add(workflow)
    db.flush()
    # Validated at write time, not just at run time. A graph that cannot be
    # ordered is bad input, and returning 201 for it means the failure surfaces
    # later as a 500 from somewhere unrelated.
    try:
        sync_steps(db, workflow)
    except InvalidDag as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    db.commit()
    db.refresh(workflow)
    return workflow


def live_workflow(db: Session, workflow_id: uuid.UUID) -> Workflow:
    """Fetch a workflow that has not been deleted, or 404.

    Deleted is indistinguishable from absent on purpose: once a caller has
    deleted something, "it is gone" is the only answer that is useful, and a
    distinct 410 would just be a second thing to handle.
    """
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")
    return workflow


@app.get("/workflows", response_model=list[WorkflowRead])
def list_workflows(db: Session = Depends(get_db)):
    return db.query(Workflow).filter(Workflow.deleted_at.is_(None)).all()

@app.get("/workflows/{workflow_id}", response_model=WorkflowRead)
def get_workflow(workflow_id: uuid.UUID, db: Session = Depends(get_db)):
    workflow = live_workflow(db, workflow_id)
    return workflow

@app.patch("/workflows/{workflow_id}", response_model=WorkflowRead)
def update_workflow(
    workflow_id: uuid.UUID,
    payload: WorkflowUpdate,
    db: Session = Depends(get_db),
):
    workflow = live_workflow(db, workflow_id)

    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(workflow, field, value)

    if "dag_json" in changes:
        # Copy-on-write: a new version, a new set of steps rows. Existing runs
        # stay pinned to the version they started on, so their step_results
        # keep describing the graph that actually produced them.
        workflow.version += 1
        try:
            sync_steps(db, workflow)
        except InvalidDag as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    db.commit()
    db.refresh(workflow)
    return workflow

@app.delete("/workflows/{workflow_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_workflow(workflow_id: uuid.UUID, db: Session = Depends(get_db)):
    """Soft delete.

    db.delete() raised ForeignKeyViolation for anything that had ever been
    materialised into steps -- which is every workflow, since creation writes
    them. Cascading would have worked and taken the run history with it.
    """
    workflow = live_workflow(db, workflow_id)
    workflow.deleted_at = datetime.now(timezone.utc)
    db.commit()

@app.post("/runs", response_model=RunRead, status_code=status.HTTP_201_CREATED)
def create_run(payload: RunCreate, db: Session = Depends(get_db)):
    # A deleted workflow cannot be started. Without this the run would be
    # created and published, spending worker time and LLM budget on something
    # the owner has already thrown away.
    workflow = live_workflow(db, payload.workflow_id)

    try:
        topological_sort(workflow.dag_json)
        input_vars = resolve_inputs(workflow.dag_json, payload.input_vars)
    except (InvalidDag, MissingInputs) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # Pinned at creation: a retry must resume against the graph this run
    # started on, not whatever it has been edited into since. The resolved
    # inputs are pinned the same way.
    run = Run(
        workflow_id=payload.workflow_id,
        triggered_by=payload.triggered_by,
        input_vars=input_vars,
        status="PENDING",
        workflow_version=workflow.version,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    step_ids = {
        step.node_id: step.id
        for step in db.query(Step).filter(
            Step.workflow_id == workflow.id, Step.version == run.workflow_version
        )
    }

    published_at = datetime.now(timezone.utc).isoformat()
    for node in ready_steps(workflow.dag_json):
        publish_step(
            {
                "run_id": str(run.id),
                # node_id is graph identity, step_id is database identity. The
                # worker keys locks on the former and the step_results FK on
                # the latter.
                "node_id": node["id"],
                "step_id": str(step_ids[node["id"]]),
                "step_type": node.get("type"),
                "attempt": 1,
                "config": node.get("config", {}),
                "input_vars": input_vars,
                "published_at": published_at,
            }
        )
    flush()

    return run

@app.post("/runs/{run_id}/retry", response_model=RunRead)
def retry_run_endpoint(
    run_id: uuid.UUID,
    from_node_id: str | None = None,
    db: Session = Depends(get_db),
):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")

    try:
        republished = retry_run(db, run, from_node_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not republished:
        # Nothing failed, so there is nothing to resume. 409 rather than a
        # silent 200: the caller asked for work that does not exist.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="run has no failed steps to retry",
        )

    db.refresh(run)
    return run


@app.get("/runs/{run_id}", response_model=RunRead)
def get_run(run_id: uuid.UUID, db: Session = Depends(get_db)):
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return run

@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}