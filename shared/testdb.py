"""Remove what a test session wrote to the dev database.

The suites run against the same Postgres that `make web` shows, so every run
left its workflows behind: sixty after one `make test`, all of them in the
workflow list next to the demos. Rolling back a transaction per test is not an
option here, because the orchestrator's endpoints and the workers commit on
their own connections.

Rows are selected by time against the database's clock rather than the test
process's, so a container with a skewed clock cannot widen the window. Anything
created during the session goes, including anything you created by hand in the
UI while tests were running. Set KEEP_TEST_DATA=1 to keep it all for debugging.
"""

import os
from datetime import datetime

from sqlalchemy import text

# Children before parents. step_results points at both runs and steps, so it
# goes first; workflows go last.
_CLEANUP = (
    """
    DELETE FROM step_results
    WHERE run_id IN (SELECT id FROM runs WHERE started_at >= :since
                     OR workflow_id IN (SELECT id FROM workflows WHERE created_at >= :since))
       OR step_id IN (SELECT id FROM steps
                      WHERE workflow_id IN (SELECT id FROM workflows WHERE created_at >= :since))
    """,
    """
    DELETE FROM runs WHERE started_at >= :since
       OR workflow_id IN (SELECT id FROM workflows WHERE created_at >= :since)
    """,
    "DELETE FROM steps WHERE workflow_id IN (SELECT id FROM workflows WHERE created_at >= :since)",
    "DELETE FROM workflow_versions WHERE workflow_id IN (SELECT id FROM workflows WHERE created_at >= :since)",
    "DELETE FROM workflows WHERE created_at >= :since",
)


def db_now(engine) -> datetime:
    with engine.connect() as conn:
        return conn.execute(text("SELECT now()")).scalar_one()


def cleanup_since(engine, since: datetime) -> None:
    if os.environ.get("KEEP_TEST_DATA") == "1":
        return
    with engine.begin() as conn:
        for statement in _CLEANUP:
            conn.execute(text(statement), {"since": since})
