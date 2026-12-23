from fastapi import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest
from sqlalchemy import func, select

from app.api.routes import ReadSession
from app.db.models import Asset, Incident
from app.domain.state import State


def metrics(session: ReadSession) -> Response:
    registry = CollectorRegistry()
    assets = Gauge("netmon_assets", "Assets by state", ["state"], registry=registry)
    incidents = Gauge("netmon_open_incidents", "Open incidents", registry=registry)
    counts = {
        state: count
        for state, count in session.execute(select(Asset.state, func.count()).group_by(Asset.state))
    }
    for state in State:
        assets.labels(state).set(counts.get(state, 0))
    incidents.set(
        session.scalar(
            select(func.count()).select_from(Incident).where(Incident.closed_at.is_(None))
        )
        or 0
    )
    return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})
