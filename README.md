# network-asset-monitor

Monitora ativos de rede com checagens HTTP, TCP e ping. Registra falhas confirmadas e recuperações.

[![CI](https://github.com/diogocarvalhodev/network-asset-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/diogocarvalhodev/network-asset-monitor/actions/workflows/ci.yml)

![Queda e recuperação no Grafana](docs/demo.gif)

## Como testar em 2 minutos

Com Docker e Compose instalados, na raiz do projeto:

```sh
docker compose up --build -d --wait
```

A primeira construção pode levar alguns minutos. As migrações rodam automaticamente.
Em um banco novo, três ativos de exemplo são cadastrados. O serviço falso alterna sua
resposta HTTP entre 204 e 503 a cada 60 segundos. TCP e ping continuam disponíveis.

Acompanhe `demo-web` pela API e os totais no painel. Após duas falhas seguidas, o ativo fica
`down` e um incidente abre. Após dois sucessos seguidos, volta a `ok` e o incidente fecha.
No painel, os estados `ok`, `degraded`, `down` e `unknown` da API aparecem como
Normal, Instável, Fora do ar e Sem dados ainda.

- Grafana: <http://127.0.0.1:3000> (usuário `admin`, senha `local-example-password`).
- Prometheus: <http://127.0.0.1:9090>.
- API: <http://127.0.0.1:8010/docs> (use **Authorize** com a chave `local-example-key-not-a-secret`).
- PostgreSQL: banco `netmon`, usuário `demo`, senha `demo_password`. Consulte a porta local com `docker compose port db 5432`.

As portas publicadas ficam restritas à máquina local. Os valores acima são os padrões
do Compose. Veja as opções em [`.env.example`](.env.example).

No Bash:

```bash
curl -H "X-API-Key: local-example-key-not-a-secret" http://127.0.0.1:8010/assets
curl -H "X-API-Key: local-example-key-not-a-secret" http://127.0.0.1:8010/incidents
```

No PowerShell:

```powershell
curl.exe -H "X-API-Key: local-example-key-not-a-secret" http://127.0.0.1:8010/assets
curl.exe -H "X-API-Key: local-example-key-not-a-secret" http://127.0.0.1:8010/incidents
```

Em Bash ou PowerShell, consulte os webhooks recebidos e, se quiser, suba um segundo worker:

```sh
docker compose logs --tail 50 fake
docker compose up -d --wait --scale worker=2
```

Encerre com `docker compose down`. Os dados ficam no volume do PostgreSQL.
Com `--volumes`, o comando apaga também os dados.

## O que ele faz

- Cadastra, altera e remove ativos pela API. Lista o histórico de checagens e incidentes com paginação.
- Executa checagens HTTP, TCP e ping em workers concorrentes, com o PostgreSQL como fila.
- Confirma falhas e recuperações por resultados consecutivos. Registra a abertura e o fechamento de incidentes.
- Envia avisos por webhook após o commit, em uma fila separada das checagens.
- Expõe métricas para o Prometheus e um painel com seis indicadores no Grafana.

## Arquitetura

```mermaid
flowchart LR
    Client[Cliente HTTP] --> API[FastAPI]
    API -->|Cadastro e consultas| DB[(PostgreSQL)]
    Worker[Worker asyncio] -->|Claim e resultado| DB
    Worker -->|HTTP, TCP e ping| Targets[Alvos]
    Worker -->|POST após commit| Webhook[Destino do webhook]
    Prometheus -->|Coleta métricas| API
    Prometheus -->|Coleta métricas| Worker
    Grafana -->|Consulta métricas| Prometheus
```

Na demonstração, os alvos e o destino do webhook estão no serviço falso.

## Decisões e trade-offs

- O PostgreSQL serve de fila. O lease permite retomar trabalho após uma falha do worker, mas a checagem pode se repetir.
- Dois resultados consecutivos confirmam a queda ou a recuperação por padrão. Isso evita incidentes por falhas isoladas, ao custo de atrasar a confirmação.
- A checagem e o webhook validam os IPs antes da conexão. Isso reduz o risco de SSRF e exige autorização explícita para acessar redes privadas.

Veja [docs/decisoes.md](docs/decisoes.md).

## Testes

Com Python 3.12, uv, GNU Make e Docker Compose, rode `make check`.
O comando verifica lint, formato, tipos e testes. Os testes cobrem transições de estado,
concorrência, lease, incidentes, SSRF, webhook e API. Usam PostgreSQL real e simulam os alvos.

Com `DATABASE_URL` definida no terminal, os testes criam e removem bancos isolados no servidor indicado.
O usuário precisa de permissão `CREATEDB`. Sem essa variável, o comando sobe um PostgreSQL temporário pelo Compose.

`make scenario` executa o cenário completo com dois workers em um projeto Compose separado.
Verifica a queda, a recuperação, os dois webhooks, a coleta de métricas e os dados dos seis painéis.
Remove os recursos do cenário ao terminar. Requer Docker, Compose, uv e GNU Make.

## Limites conhecidos

- A alternância entre sucesso e falha pode manter o ativo em `degraded` indefinidamente.
- Uma checagem pode se repetir após o vencimento do lease. O resultado de uma tentativa vencida é descartado.
- O webhook é de melhor esforço. Uma fila cheia, falha de entrega ou saída do worker pode perder o aviso. Não há novas tentativas.
- A tabela `check_result` cresce a cada resultado aplicado, sem limpeza automática. Excluir um ativo remove seu histórico.
- Uma consulta DNS presa ocupa uma thread até o sistema responder. Muitas consultas presas podem causar timeout em outros ativos cadastrados por nome.
- A API usa uma única chave e o Compose serve HTTP sem TLS. `/health`, `/metrics` e a documentação são públicos. O `/health` verifica a aplicação HTTP.

## Uso de IA

Desenvolvido com apoio de agentes de IA; especificação, revisão e decisões são minhas.
