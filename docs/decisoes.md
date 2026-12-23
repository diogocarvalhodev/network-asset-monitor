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

## 3. Estados e confirmação

A transição é uma função pura de estado, sequências, limiares e resultado. Uma falha
zera a sequência de sucessos e vice-versa. O primeiro sucesso em `unknown` leva a
`ok`. Os limiares (2 por padrão) confirmam a queda e a recuperação, evitando incidentes
por falhas isoladas, ao custo de atrasar a confirmação. Enquanto `down`, o incidente
permanece aberto até atingir o limiar de recuperação. Alternância em `degraded` pode
manter o ativo nesse estado indefinidamente. A unicidade da tentativa e do incidente
aberto é garantida pelo PostgreSQL.

## 4. Índices

- Índice parcial de `asset(next_check_at)` para buscar ativos habilitados com checagem vencida.
- Índice de `check_result(asset_id, at)` para consultar o histórico de um ativo em ordem temporal.
