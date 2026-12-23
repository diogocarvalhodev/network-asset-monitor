# network-asset-monitor

Monitor de ativos de rede: checagens HTTP, TCP e ping, com estados confirmados e incidentes.

> Em construção: API, checagens, incidentes e métricas estão disponíveis.

O aviso de incidente por webhook é de melhor esforço e pode se perder em falhas de entrega,
fila cheia ou encerramento do worker. Veja [as decisões](docs/decisoes.md).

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
