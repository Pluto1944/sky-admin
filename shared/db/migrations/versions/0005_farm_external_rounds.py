"""Record CFA schedules when they are announced."""
from alembic import op

from shared.db.farm_external_schema import FARM_EXTERNAL_ROUND_DDL

revision = "0005_farm_external_rounds"
down_revision = "0004_farm_external_matches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(FARM_EXTERNAL_ROUND_DDL)


def downgrade() -> None:
    op.drop_table("farm_external_rounds")
