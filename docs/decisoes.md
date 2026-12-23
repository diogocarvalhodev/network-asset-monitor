# Decisões

## 1. Stack
Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, httpx, asyncio e prometheus-client, com
versões travadas em `uv.lock`. Sem Celery: o PostgreSQL será a fila do worker.

## 2. Origem do código
O código é escrito do zero. Só o tooling foi copiado de outro projeto meu, o
`pncp-tender-monitor`, e adaptado: `scripts/check.py`, `Makefile`, `Dockerfile`,
`.dockerignore`, `docker-compose.yml`, workflow de CI, `.gitignore`, `.python-version`,
`LICENSE`, configuração do Alembic e configuração das ferramentas no `pyproject.toml`.
Nenhuma regra de negócio veio de lá.
