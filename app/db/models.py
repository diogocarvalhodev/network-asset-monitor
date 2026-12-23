from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Asset(Base):
    __tablename__ = "asset"
    __table_args__ = (
        CheckConstraint("kind IN ('http', 'tcp', 'ping')", name="ck_asset_kind"),
        CheckConstraint("state IN ('unknown', 'ok', 'degraded', 'down')", name="ck_asset_state"),
        CheckConstraint("interval_s >= 1", name="ck_asset_interval"),
        CheckConstraint("timeout_ms BETWEEN 1 AND 10000", name="ck_asset_timeout"),
        CheckConstraint("fail_threshold >= 1", name="ck_asset_fail_threshold"),
        CheckConstraint("recover_threshold >= 1", name="ck_asset_recover_threshold"),
        CheckConstraint(
            "(claim_token IS NULL) = (lease_until IS NULL)", name="ck_asset_claim_pair"
        ),
        Index("ix_asset_enabled_next_check_at", "next_check_at", postgresql_where=text("enabled")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(4))
    target: Mapped[str] = mapped_column(Text)
    interval_s: Mapped[int]
    timeout_ms: Mapped[int]
    fail_threshold: Mapped[int] = mapped_column(server_default=text("2"))
    recover_threshold: Mapped[int] = mapped_column(server_default=text("2"))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    state: Mapped[str] = mapped_column(String(8), server_default=text("'unknown'"))
    fail_streak: Mapped[int] = mapped_column(server_default=text("0"))
    success_streak: Mapped[int] = mapped_column(server_default=text("0"))
    next_check_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    claim_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CheckResult(Base):
    __tablename__ = "check_result"
    __table_args__ = (Index("ix_check_result_asset_at", "asset_id", "at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"))
    attempt_id: Mapped[UUID] = mapped_column(unique=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    success: Mapped[bool]
    latency_ms: Mapped[float | None]
    error: Mapped[str | None] = mapped_column(String(64))


class Incident(Base):
    __tablename__ = "incident"
    __table_args__ = (
        Index(
            "ix_incident_open_asset",
            "asset_id",
            unique=True,
            postgresql_where=text("closed_at IS NULL"),
        ),
        Index("ix_incident_asset_id", "asset_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(String(64))
    close_reason: Mapped[str | None] = mapped_column(String(64))
