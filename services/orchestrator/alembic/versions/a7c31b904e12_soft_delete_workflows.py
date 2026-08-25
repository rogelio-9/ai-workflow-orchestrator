"""soft delete workflows

Hard deletion is not available here: steps, runs and step_results all hold
foreign keys back to workflows, so DELETE has failed with a
ForeignKeyViolation since steps were introduced. Cascading would work
mechanically but would destroy the run history -- what a workflow did, how long
it took, what it cost -- which is the record this system exists to keep.

A timestamp instead. Deleting hides the workflow and its runs from the API;
the rows stay for recovery and audit.

Revision ID: a7c31b904e12
Revises: fe01aadf81e3
"""

import sqlalchemy as sa
from alembic import op

revision = "a7c31b904e12"
down_revision = "fe01aadf81e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflows",
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    # Partial index: every listing query filters `deleted_at IS NULL`, and
    # indexing only the live rows keeps it small however much is deleted.
    op.create_index(
        "idx_workflows_live",
        "workflows",
        ["created_by"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_workflows_live", table_name="workflows")
    op.drop_column("workflows", "deleted_at")
