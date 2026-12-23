"""Create assets, check results and incidents."""

import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(4), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("interval_s", sa.Integer(), nullable=False),
        sa.Column("timeout_ms", sa.Integer(), nullable=False),
        sa.Column("fail_threshold", sa.Integer(), server_default=sa.text("2"), nullable=False),
        sa.Column("recover_threshold", sa.Integer(), server_default=sa.text("2"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("state", sa.String(8), server_default=sa.text("'unknown'"), nullable=False),
        sa.Column("fail_streak", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("success_streak", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "next_check_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('http', 'tcp', 'ping')", name="ck_asset_kind"),
        sa.CheckConstraint("state IN ('unknown', 'ok', 'degraded', 'down')", name="ck_asset_state"),
        sa.CheckConstraint("interval_s >= 1", name="ck_asset_interval"),
        sa.CheckConstraint("timeout_ms BETWEEN 1 AND 10000", name="ck_asset_timeout"),
        sa.CheckConstraint("fail_threshold >= 1", name="ck_asset_fail_threshold"),
        sa.CheckConstraint("recover_threshold >= 1", name="ck_asset_recover_threshold"),
        sa.CheckConstraint(
            "(claim_token IS NULL) = (lease_until IS NULL)", name="ck_asset_claim_pair"
        ),
    )
    op.create_index(
        "ix_asset_enabled_next_check_at",
        "asset",
        ["next_check_at"],
        postgresql_where=sa.text("enabled"),
    )
    op.create_table(
        "check_result",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "asset_id", sa.Integer(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("attempt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Float()),
        sa.Column("error", sa.String(64)),
    )
    op.create_index("ix_check_result_asset_at", "check_result", ["asset_id", "at"])
    op.create_table(
        "incident",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "asset_id", sa.Integer(), sa.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("close_reason", sa.String(64)),
    )
    op.create_index(
        "ix_incident_open_asset",
        "incident",
        ["asset_id"],
        unique=True,
        postgresql_where=sa.text("closed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("incident")
    op.drop_table("check_result")
    op.drop_table("asset")
