"""Leave the dev database as the suite found it.

See shared/testdb.py for why this deletes by time rather than rolling back.
"""

import sys
from pathlib import Path

import pytest
from sqlalchemy import text

_SHARED = Path(__file__).resolve().parents[3] / "shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

from testdb import cleanup_since, db_now  # noqa: E402


@pytest.fixture(autouse=True, scope="session")
def _clean_up_test_rows():
    from app.db import engine

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        # Per-test fixtures already skip without Postgres; nothing to clean.
        yield
        return

    since = db_now(engine)
    yield
    cleanup_since(engine, since)
