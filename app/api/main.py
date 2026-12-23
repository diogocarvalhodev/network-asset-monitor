import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from hmac import compare_digest

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from app.api.metrics import metrics
from app.api.routes import API_KEY_HEADER, router
from app.api.schemas import AssetCreate, AssetPatch, Health
from app.checks.policy import TargetPolicy, TargetRejected
from app.settings import allowed_private_networks, api_key, database_url

logger = logging.getLogger(__name__)

# Refuse to start with an invalid network policy.
allowed_private_networks()

# Everything else requires the key, including routes added later.
PUBLIC_PATHS = frozenset({"/health", "/metrics", "/docs", "/docs/oauth2-redirect", "/openapi.json"})
# The only names an error location may repeat. Any other one was written by the client.
KNOWN_LOCATIONS = frozenset(
    {"body", "path", "query", "asset_id", "page", "size", "status"}
    | AssetCreate.model_fields.keys()
    | AssetPatch.model_fields.keys()
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # A URL holds whatever the client put in it, a key included. Done here because Uvicorn
    # configures logging, which re-enables loggers, possibly after this module is imported.
    logging.getLogger("uvicorn.access").disabled = True
    # Any invalid setting raises here and the API does not start.
    app.state.api_key = api_key().encode()
    app.state.policy = TargetPolicy(allowed_private_networks())
    engine = create_engine(
        database_url(),
        hide_parameters=True,
        pool_pre_ping=True,
        pool_timeout=5,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=5000"},
    )
    app.state.engine = engine
    # One snapshot per read, so a page and its total agree while the worker writes.
    app.state.read_engine = engine.execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    )
    try:
        yield
    finally:
        engine.dispose()


app = FastAPI(title="Network Asset Monitor", lifespan=lifespan, redoc_url=None)
app.include_router(router)
app.add_api_route("/metrics", metrics, methods=["GET"], response_class=PlainTextResponse)


@app.middleware("http")
async def require_api_key(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    # Runs before the body is read, so a request without the key learns nothing else.
    if request.scope["path"] not in PUBLIC_PATHS:
        # Header values arrive decoded as latin-1; encoding restores the bytes sent.
        sent = request.headers.get(API_KEY_HEADER, "").encode("latin-1")
        if not compare_digest(sent, request.app.state.api_key):
            return JSONResponse({"detail": "Chave de API ausente ou inválida."}, status_code=401)
    try:
        return await call_next(request)
    except Exception as error:
        # Only the exception type: messages may carry targets, SQL or connection details.
        logger.error("unexpected error: %s", type(error).__name__)
        return JSONResponse({"detail": "Erro interno."}, status_code=500)


@app.exception_handler(RequestValidationError)
def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
    # The default response repeats the input, which may hold a target.
    detail = [
        {
            "loc": [
                part if isinstance(part, int) or part in KNOWN_LOCATIONS else "<unknown>"
                for part in item["loc"]
            ],
            "type": item["type"],
            "msg": item["msg"],
        }
        for item in error.errors()
    ]
    return JSONResponse({"detail": detail}, status_code=422)


@app.exception_handler(TargetRejected)
def target_rejected(request: Request, error: TargetRejected) -> JSONResponse:
    return JSONResponse({"detail": error.code.value}, status_code=422)


@app.exception_handler(SQLAlchemyError)
def database_unavailable(request: Request, error: SQLAlchemyError) -> JSONResponse:
    logger.error("database error: %s", type(error).__name__)
    return JSONResponse({"detail": "Banco de dados indisponível."}, status_code=503)


@app.get("/health")
def health() -> Health:
    return Health(status="ok")
