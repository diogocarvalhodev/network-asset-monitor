"""Reads and writes behind the API. Changes to an asset lock the same row the worker locks."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Engine, Select, delete, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.checks.policy import CheckKind, TargetPolicy
from app.db.models import Asset, CheckResult, Incident
from app.domain.state import State

IncidentStatus = Literal["open", "closed"]


def create_asset(engine: Engine, policy: TargetPolicy, values: dict[str, Any]) -> Asset:
    policy.parse(CheckKind(values["kind"]), values["target"])
    with Session(engine, expire_on_commit=False) as session, session.begin():
        asset = Asset(**values)
        session.add(asset)
        return asset


def update_asset(
    engine: Engine, policy: TargetPolicy, asset_id: int, values: dict[str, Any]
) -> Asset | None:
    """Apply a partial change. Raises TargetRejected, leaving the asset untouched."""
    with Session(engine, expire_on_commit=False) as session, session.begin():
        asset = session.scalar(select(Asset).where(Asset.id == asset_id).with_for_update())
        if asset is None:
            return None
        changes = {key: value for key, value in values.items() if value != getattr(asset, key)}
        retargeted = "kind" in changes or "target" in changes
        disabled = changes.get("enabled") is False
        enabled = changes.get("enabled") is True
        if retargeted:
            kind = CheckKind(changes.get("kind", asset.kind))
            policy.parse(kind, changes.get("target", asset.target))
        for key, value in changes.items():
            setattr(asset, key, value)

        if not (retargeted or disabled or enabled):
            return asset
        # Read the clock only after the row lock, as the worker does.
        now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
        now = now.astimezone(UTC)
        if retargeted or enabled:
            asset.next_check_at = now
        if retargeted or disabled:
            asset.state = State.UNKNOWN
            asset.fail_streak = 0
            asset.success_streak = 0
            asset.claim_token = None
            asset.lease_until = None
            incident = session.scalar(
                select(Incident).where(Incident.asset_id == asset.id, Incident.closed_at.is_(None))
            )
            if incident is not None:
                incident.closed_at = now
                incident.close_reason = "asset_disabled" if disabled else "target_changed"
        return asset


def delete_asset(engine: Engine, asset_id: int) -> bool:
    """Delete the asset; the database removes its results and incidents."""
    with Session(engine) as session, session.begin():
        statement = delete(Asset).where(Asset.id == asset_id).returning(Asset.id)
        return session.scalar(statement) is not None


def _page[T](
    session: Session,
    statement: Select[tuple[T]],
    order_by: Sequence[InstrumentedAttribute[Any] | Any],
    offset: int,
    limit: int,
) -> tuple[Sequence[T], int]:
    total = session.scalar(select(func.count()).select_from(statement.subquery()))
    rows = session.scalars(statement.order_by(*order_by).offset(offset).limit(limit)).all()
    return rows, total or 0


def list_assets(session: Session, offset: int, limit: int) -> tuple[Sequence[Asset], int]:
    return _page(session, select(Asset), [Asset.id], offset, limit)


def list_checks(
    session: Session, asset_id: int, offset: int, limit: int
) -> tuple[Sequence[CheckResult], int]:
    statement = select(CheckResult).where(CheckResult.asset_id == asset_id)
    order = [CheckResult.at.desc(), CheckResult.id.desc()]
    return _page(session, statement, order, offset, limit)


def list_incidents(
    session: Session, status: IncidentStatus | None, offset: int, limit: int
) -> tuple[Sequence[Incident], int]:
    statement = select(Incident)
    if status == "open":
        statement = statement.where(Incident.closed_at.is_(None))
    elif status == "closed":
        statement = statement.where(Incident.closed_at.is_not(None))
    return _page(session, statement, [Incident.id.desc()], offset, limit)
