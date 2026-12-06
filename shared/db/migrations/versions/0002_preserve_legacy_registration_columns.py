"""Preserve legacy registration columns from existing SQLite databases.

Revision ID: 0002_reg_legacy_cols
Revises: 0001_initial_schema
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_reg_legacy_cols"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Older SQLite files retain these columns after the application moved to
    # team_info. Preserve them so full database migration does not discard data.
    op.add_column("registrations", sa.Column("prev_rank", sa.Integer(), nullable=True))
    op.add_column("registrations", sa.Column("team_name", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("registrations", "team_name")
    op.drop_column("registrations", "prev_rank")
