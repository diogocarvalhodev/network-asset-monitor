"""Index incidents by asset, for the cascading delete."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_incident_asset_id", "incident", ["asset_id"])


def downgrade() -> None:
    op.drop_index("ix_incident_asset_id", table_name="incident")
