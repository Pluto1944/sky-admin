"""Index observability retention selection and cascading foreign keys.

Revision ID: 0003_observability_indexes
Revises: 0002_reg_legacy_cols
"""
from alembic import op

revision = "0003_observability_indexes"
down_revision = "0002_reg_legacy_cols"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_sync_job_runs_started_at", "sync_job_runs", ["started_at"], unique=False,
    )
    op.create_index(
        "idx_external_requests_run_id", "external_request_events", ["run_id"], unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_external_requests_run_id", table_name="external_request_events")
    op.drop_index("idx_sync_job_runs_started_at", table_name="sync_job_runs")
