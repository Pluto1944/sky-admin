"""Store results imported from CFA and BZLM."""
from alembic import op

from shared.db.farm_external_schema import FARM_EXTERNAL_DDL

revision = "0004_farm_external_matches"
down_revision = "0003_observability_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in FARM_EXTERNAL_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("farm_external_matches")
