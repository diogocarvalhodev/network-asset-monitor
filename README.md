# network-asset-monitor

Monitor de ativos de rede: checagens HTTP, TCP e ping, com estados confirmados e incidentes.

> Em construção: API, checagens, incidentes e métricas estão disponíveis.

O aviso de incidente por webhook é de melhor esforço e pode se perder em falhas de entrega,
fila cheia ou encerramento do worker. Veja [as decisões](docs/decisoes.md).

## Como testar em 2 minutos

Requer Docker.

```sh
docker compose up --build -d --wait
```

Sobem a API, o worker, o PostgreSQL, o Prometheus, o Grafana e um serviço falso que alterna entre
saudável e com erro a cada 60 s. Três ativos de exemplo são cadastrados sozinhos.

- Painel: <http://127.0.0.1:3000> (usuário `admin`, senha `local-example-password`).
- Prometheus: <http://127.0.0.1:9090>.
- API: <http://127.0.0.1:8010/docs> (chave `local-example-key-not-a-secret`).

```sh
curl -H "X-API-Key: local-example-key-not-a-secret" http://127.0.0.1:8010/incidents
docker compose logs -f fake        # webhooks recebidos
docker compose up -d --wait --scale worker=2
docker compose down                # com --volumes, apaga também os dados
```

`make scenario` roda o ciclo completo sozinho (queda, incidente, recuperação, webhooks e métricas)
num projeto Compose separado, e o remove no fim. Requer Docker e `uv`.

## Testes

`make check` roda `ruff`, `mypy` e `pytest`. Requer `uv`; sem `DATABASE_URL`, também requer
Docker para subir um PostgreSQL temporário.

## Uso de IA

Desenvolvido com apoio de agentes de IA; especificação, revisão e decisões são minhas.
