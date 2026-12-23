# network-asset-monitor

Monitor de ativos de rede: checagens HTTP, TCP e ping, com estados confirmados e incidentes.

> Em construção: hoje o projeto só tem a base (API com `/health`, PostgreSQL, Alembic e CI).

## Como testar em 2 minutos

Requer Docker.

```sh
docker compose up --build -d --wait
curl http://127.0.0.1:8010/health
docker compose down
```

## Testes

`make check` roda `ruff`, `mypy` e `pytest`. Requer `uv`; sem `DATABASE_URL`, também requer
Docker para subir um PostgreSQL temporário.

## Uso de IA

Desenvolvido com apoio de agentes de IA; especificação, revisão e decisões são minhas.
