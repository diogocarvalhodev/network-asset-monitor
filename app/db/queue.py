from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import Engine, func, or_, select
from sqlalchemy.orm import Session

from app.checks.result import CheckOutcome
from app.db.models import Asset, CheckResult, Incident
from app.domain.state import State, transition

LEASE = timedelta(seconds=30)


@dataclass(frozen=True)
class Claim:
    asset_id: int
    token: UUID
    kind: str
    target: str
    timeout_ms: int


@dataclass(frozen=True)
class IncidentEvent:
    event: Literal["incident.opened", "incident.recovered"]
    incident_id: int
    asset_id: int
    asset_name: str
    at: datetime
    reason: str


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    notification: IncidentEvent | None = None

    @property
    def opened_incident(self) -> bool:
        return self.notification is not None and self.notification.event == "incident.opened"

    @property
    def closed_incident(self) -> bool:
        return self.notification is not None and self.notification.event == "incident.recovered"


def _database_now(session: Session) -> datetime:
    now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    return now.astimezone(UTC)


def claim_due(engine: Engine, limit: int) -> list[Claim]:
    if limit <= 0:
        return []
    with Session(engine) as session, session.begin():
        assets = session.scalars(
            select(Asset)
            .where(
                Asset.enabled,
                Asset.next_check_at <= func.clock_timestamp(),
                or_(Asset.lease_until.is_(None), Asset.lease_until <= func.clock_timestamp()),
            )
            .order_by(Asset.next_check_at, Asset.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        lease_until = _database_now(session) + LEASE
        claims = []
        for asset in assets:
            token = uuid4()
            asset.claim_token = token
            asset.lease_until = lease_until
            claims.append(Claim(asset.id, token, asset.kind, asset.target, asset.timeout_ms))
        return claims


def apply_result(engine: Engine, claim: Claim, outcome: CheckOutcome) -> ApplyResult:
    with Session(engine) as session, session.begin():
        asset = session.scalar(select(Asset).where(Asset.id == claim.asset_id).with_for_update())
        if asset is None:
            return ApplyResult(applied=False)

        # A transaction may have waited for the row. Read the actual database time now.
        now = _database_now(session)
        if (
            not asset.enabled
            or asset.claim_token != claim.token
            or asset.lease_until is None
            or asset.lease_until <= now
        ):
            return ApplyResult(applied=False)

        change = transition(
            State(asset.state),
            asset.fail_streak,
            asset.success_streak,
            asset.fail_threshold,
            asset.recover_threshold,
            outcome.success,
        )
        session.add(
            CheckResult(
                asset_id=asset.id,
                attempt_id=claim.token,
                at=now,
                success=outcome.success,
                latency_ms=outcome.latency_ms,
                error=outcome.error,
            )
        )
        incident = None
        if change.open_incident:
            incident = Incident(asset_id=asset.id, opened_at=now, reason=outcome.error)
            session.add(incident)
        if change.close_incident:
            incident = session.scalars(
                select(Incident).where(Incident.asset_id == asset.id, Incident.closed_at.is_(None))
            ).one()
            incident.closed_at = now
            incident.close_reason = "recovered"

        asset.state = change.state
        asset.fail_streak = change.fail_streak
        asset.success_streak = change.success_streak
        asset.next_check_at = now + timedelta(seconds=asset.interval_s)
        asset.claim_token = None
        asset.lease_until = None

        notification = None
        if incident is not None:
            session.flush()
            notification = IncidentEvent(
                "incident.opened" if change.open_incident else "incident.recovered",
                incident.id,
                asset.id,
                asset.name,
                now,
                incident.reason if change.open_incident else "recovered",
            )
        return ApplyResult(True, notification)
