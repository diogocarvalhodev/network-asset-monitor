FROM ghcr.io/astral-sh/uv:0.12.15 AS uv
FROM python:3.12-slim

WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
RUN useradd --create-home --uid 10001 appuser
COPY app ./app
COPY alembic.ini ./
COPY alembic ./alembic

USER appuser
EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
