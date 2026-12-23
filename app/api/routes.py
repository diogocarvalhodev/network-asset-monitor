from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Security
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from app.api.schemas import AssetCreate, AssetOut, AssetPatch, CheckOut, IncidentOut, Page
from app.db import assets
from app.db.models import Asset

API_KEY_HEADER = "X-API-Key"

# The middleware enforces the key; this only tells the OpenAPI docs about it.
router = APIRouter(
    dependencies=[Security(APIKeyHeader(name=API_KEY_HEADER, auto_error=False))],
)


def get_read_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.read_engine) as session:
        yield session


@dataclass(frozen=True)
class Pagination:
    page: int
    size: int

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.size


def pagination(
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Pagination:
    return Pagination(page, size)


ReadSession = Annotated[Session, Depends(get_read_session)]
PaginationDep = Annotated[Pagination, Depends(pagination)]
AssetId = Annotated[int, Path(ge=1, le=2_147_483_647)]


def _not_found() -> HTTPException:
    return HTTPException(404, "Ativo não encontrado.")


@router.post("/assets", status_code=201)
def create_asset(request: Request, body: AssetCreate) -> AssetOut:
    state = request.app.state
    asset = assets.create_asset(state.engine, state.policy, body.model_dump())
    return AssetOut.model_validate(asset)


@router.get("/assets")
def list_assets(session: ReadSession, paging: PaginationDep) -> Page[AssetOut]:
    rows, total = assets.list_assets(session, paging.offset, paging.size)
    items = [AssetOut.model_validate(row) for row in rows]
    return Page(items=items, page=paging.page, size=paging.size, total=total)


@router.get("/assets/{asset_id}")
def get_asset(session: ReadSession, asset_id: AssetId) -> AssetOut:
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise _not_found()
    return AssetOut.model_validate(asset)


@router.patch("/assets/{asset_id}")
def update_asset(request: Request, asset_id: AssetId, body: AssetPatch) -> AssetOut:
    state = request.app.state
    asset = assets.update_asset(
        state.engine, state.policy, asset_id, body.model_dump(exclude_unset=True)
    )
    if asset is None:
        raise _not_found()
    return AssetOut.model_validate(asset)


@router.delete("/assets/{asset_id}", status_code=204)
def delete_asset(request: Request, asset_id: AssetId) -> None:
    if not assets.delete_asset(request.app.state.engine, asset_id):
        raise _not_found()


@router.get("/assets/{asset_id}/checks")
def list_checks(session: ReadSession, asset_id: AssetId, paging: PaginationDep) -> Page[CheckOut]:
    if session.get(Asset, asset_id) is None:
        raise _not_found()
    rows, total = assets.list_checks(session, asset_id, paging.offset, paging.size)
    items = [CheckOut.model_validate(row) for row in rows]
    return Page(items=items, page=paging.page, size=paging.size, total=total)


@router.get("/incidents")
def list_incidents(
    session: ReadSession,
    paging: PaginationDep,
    status: assets.IncidentStatus | None = None,
) -> Page[IncidentOut]:
    rows, total = assets.list_incidents(session, status, paging.offset, paging.size)
    items = [IncidentOut.model_validate(row) for row in rows]
    return Page(items=items, page=paging.page, size=paging.size, total=total)
