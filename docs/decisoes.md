# Decisões

## 1. Stack e origem do código

Usei Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, httpx, asyncio e prometheus-client.
As dependências Python estão travadas em `uv.lock`. O PostgreSQL também serve de fila (§3).

Escrevi do zero as regras de estados, fila, checagens, SSRF, webhook e métricas.
Adaptei ferramentas e trechos de infraestrutura de outro projeto meu, `pncp-tender-monitor`.
O tooling reaproveitado inclui `scripts/check.py`, `Makefile`, `Dockerfile`, `.dockerignore`,
`docker-compose.yml`, `.github/workflows/ci.yml`, `.gitignore`, `.python-version`, `LICENSE`,
a configuração do Alembic e a configuração das ferramentas em `pyproject.toml`.
Também reaproveitei a fixture de banco temporário com migrações (`tests/integration/conftest.py`),
a paginação (`app/api/routes.py` e `Page` em `app/api/schemas.py`), a leitura em snapshot, a resposta 503 e `/health`
(`app/api/main.py`), além do teste de `/health` (`tests/unit/test_health.py`).

## 2. Estados, incidentes e histórico

A transição é uma função pura (`app/domain/state.py`). Ela recebe estado, sequências, limiares e
resultado. Um resultado contrário zera a outra sequência. O primeiro sucesso em `unknown` leva a
`ok`. Com os limiares padrão de 2, a primeira falha leva a `degraded`, a segunda a `down`.
Em `down`, são necessários dois sucessos seguidos para fechar o incidente.
Isso evita incidentes por falhas isoladas. Alternância em `degraded` pode durar indefinidamente.

O intervalo é configurável por ativo. Com duas falhas, a confirmação espera mais um
intervalo após a primeira falha. Na demo, o intervalo é de 5 s. Uma queda pode levar cerca de
10 s para ser confirmada, mais o tempo das checagens, espera pela fila e pelo banco.

A transação de aplicação trava o ativo. Um índice único parcial de `incident(asset_id)` com
`closed_at IS NULL` impede dois incidentes abertos. A restrição única de `check_result.attempt_id`
impede dois registros da mesma tentativa.

Uso um índice parcial em `asset(next_check_at)` para buscar ativos habilitados e vencidos.
O índice de `check_result(asset_id, at)` ajuda a consultar o histórico. O índice completo
de `incident(asset_id)` ajuda na exclusão em cascata, inclusive dos incidentes fechados.
A listagem de incidentes usa a chave primária para ordenar.
Esses índices custam espaço e trabalho nas escritas.

O histórico cresce sem retenção automática. Excluir um ativo remove seus resultados e incidentes.
Se o volume crescer, definiria um prazo de retenção e excluiria resultados antigos em lotes.
Guardaria agregados por período, se necessário, e avaliaria particionar por data com a carga medida.

## 3. PostgreSQL como fila e lease

Cada ativo tem `next_check_at`, `claim_token` e `lease_until`. Usar o banco como fila reduz o
número de serviços e permite gravar resultado e agendamento juntos. Se a fila disputar recursos
com consultas ou precisar de prioridades e roteamento, mediria a carga e avaliaria um broker.

O worker busca só os ativos para os quais tem vagas. Usa `FOR UPDATE SKIP LOCKED` para pular linhas
travadas por outro worker, por ordem de atraso. Grava um token novo e um lease de 30 s e confirma a
transação. Após o commit, a busca ignora ativos com lease válido, mesmo sem a trava.
A checagem de rede acontece fora dessa transação e tem prazo máximo de 10 s.

Na aplicação, outra transação trava o ativo. Lê `clock_timestamp()` após a trava.
Confere se o ativo existe, está habilitado, tem o mesmo token e o lease está válido.
Grava resultado, estado, incidente e próximo horário juntos. Limpa o token e o lease.
A próxima checagem parte do instante de aplicação mais o intervalo, evitando rajadas após atrasos.

Se o worker morrer, o lease expira e outro pode assumir. A checagem pode se repetir.
Um resultado atrasado ou reaplicado é descartado. As restrições do banco também protegem o histórico (§2).

`PATCH` e `DELETE` disputam a mesma trava. Desativar o ativo ou mudar tipo ou alvo volta a `unknown`,
zera as sequências, invalida o claim e fecha o incidente na mesma transação, sem aviso de recuperação.
Reativar torna a checagem imediatamente elegível. Mudar nome, intervalo, prazo ou limiares conserva
o claim. Uma checagem em andamento usa o prazo antigo e aplica os limiares novos.

## 4. asyncio e trabalho bloqueante

As checagens esperam rede ou subprocesso. Uso `asyncio` para executar várias sem uma thread por
checagem. O SQLAlchemy é síncrono e roda em um executor próprio de threads. O DNS usa threads do
executor padrão, porque `getaddrinfo` bloqueia. O webhook tem um executor de DNS separado, de duas threads (§7).

O executor próprio do banco protege o acesso ao banco de consultas DNS presas. Seu tamanho acompanha
o pool de conexões (`WORKER_CONCURRENCY + 1` vagas). O timeout encerra a espera assíncrona,
mas uma thread DNS pode continuar ocupada. Muitas consultas presas podem causar `dns_timeout`
em ativos saudáveis cadastrados por nome.

Por processo, `WORKER_CONCURRENCY` limita checagens simultâneas (1 a 32, padrão 8).
`WORKER_POLL_INTERVAL_S` define a pausa entre buscas (1 a 60 s, padrão 1).
Conexão ao banco, espera no pool e cada instrução têm prazos de 5 s. O cliente também configura
keepalive após 5 s ociosos, com 3 sondas a cada 2 s, e `tcp_user_timeout` de 10 s, quando suportados.
Esses parâmetros ajudam a detectar uma queda de rede antes do fim do lease.
Se o PostgreSQL congelar com o TCP ainda respondendo, a instrução pode ficar presa.
O `statement_timeout` é aplicado pelo próprio PostgreSQL.

Falhas de banco na busca são registradas e o worker volta a buscar após a pausa. Um erro inesperado
na checagem ou um erro ao gravar o resultado deixa o lease expirar.
Em SIGTERM ou SIGINT, ele para de buscar e dá até 15 s para drenar checagens
e webhooks. Cancela o restante. Um watchdog força a saída após 20 s, inclusive com threads presas.

## 5. Checagens e proteção contra SSRF

SSRF ocorre quando alguém usa o servidor para acessar um destino que só ele alcança, como o banco,
a rede interna ou o serviço de metadata da nuvem. `app/checks/policy.py` concentra a política.
A API verifica a parte que dispensa DNS. O worker valida todos os endereços resolvidos na hora de conectar.
Um endereço proibido recusa o alvo inteiro, pois o dono do DNS poderia misturar um IP interno
com os públicos e tentar de novo. A conexão usa o IP validado para evitar que uma nova
consulta DNS mude o destino (DNS rebinding). Em HTTP, o nome original continua no `Host`, no SNI
e na verificação do certificado.

Por padrão, só são permitidos endereços globais. A política recusa loopback, link-local, multicast,
endereços reservados e faixas IPv6 que carregam IPv4, como mapeados, NAT64, 6to4 e Teredo.
O operador pode liberar sub-redes privadas RFC 1918 ou ULA em `ALLOWED_PRIVATE_NETWORKS`.
Loopback, link-local e metadata conhecidos continuam bloqueados. A lista de endereços especiais
de metadata é mantida à mão. Valor inválido de configuração impede a inicialização.
Usaria um firewall de saída como segunda camada em produção.

HTTP usa GET, aceita `http` e `https` e recusa credenciais na URL. Só 2xx é sucesso.
Desativa redirects e proxy do ambiente e lê apenas os cabeçalhos. Um redirect levaria a um alvo
sem validação e um proxy faria a conexão fora da política. TCP tem sucesso ao abrir a conexão.
Ping usa o binário do sistema com argumentos e o IP validado, sem shell. No Docker, roda como
usuário comum. Abrir um socket ICMP em Python exigiria mais código e, em geral, mais permissão.
Timeout e cancelamento encerram o subprocesso.

O prazo da checagem inclui DNS, conexão e resposta. A latência de sucesso inclui essas etapas
e, no ping, também o início do processo.
Se uma conexão falhar com erro de conexão, tenta o próximo IP validado dentro do mesmo prazo.
Para evitar sockets pendurados no cancelamento durante o handshake TLS, o código guarda e fecha
as conexões abertas pelo httpx. O webhook reaproveita a mesma política e conexão por IP (§7).

## 6. API com uma chave

Há um operador só. Contas e tokens com expiração seriam código sem uso aqui.
O cabeçalho `X-API-Key` usa uma chave de pelo menos 16 caracteres ASCII
imprimíveis, sem espaços nas pontas. A API exige a configuração ao subir e compara em tempo constante.
Um middleware protege todas as rotas, inclusive as novas, exceto `/health`, `/metrics`, `/docs`,
`/docs/oauth2-redirect` e `/openapi.json`. O Compose usa HTTP sem TLS. Fora da máquina local,
seria necessário TLS para proteger a chave em trânsito.

As listas usam paginação (até 100 itens por página) e um snapshot por leitura para manter itens e
total coerentes. Páginas distantes têm custo crescente de `OFFSET`. A rota `/health` verifica a API HTTP.

Os erros de validação omitem a entrada bruta e trocam nomes de campos desconhecidos por `<unknown>`.
Alvos recusados retornam códigos fixos. Erros de banco retornam uma mensagem genérica.
O log de acesso do Uvicorn é desligado para evitar registrar uma chave ou alvo na URL.
Perde-se o registro de quem chamou cada rota. Logs em nível `trace` e logs de proxies exigem cuidado próprio.

## 7. Webhook de melhor esforço

Um destino opcional (`WEBHOOK_URL`) vem do ambiente. O worker valida o formato ao iniciar e valida
o DNS a cada envio. Faz uma tentativa de POST ao primeiro IP validado, sem proxy, redirect ou leitura
do corpo da resposta. Só 2xx indica sucesso. O prazo de 5 s inclui DNS, conexão e cabeçalhos.

Após o commit, o worker coloca o evento em uma fila em memória de 64 avisos por processo, com dois consumidores.
Isso separa o envio das vagas de checagem. O JSON inclui tipo de evento, IDs do incidente e ativo,
nome do ativo, data UTC e motivo em código fixo. O alvo fica de fora. O fechamento administrativo
e resultados descartados pelo lease não geram aviso.

Sim, o aviso pode se perder. Fila cheia, falha de entrega, timeout ou encerramento descartam eventos.
Timeout pode ocorrer mesmo que o destino tenha recebido o aviso. Dois consumidores podem entregar
fora de ordem. Um resultado gravado depois da drenagem pode ficar sem aviso e métrica.
O DNS do webhook tem duas threads exclusivas. Cada consulta retém sua vaga até o resolvedor retornar.

Essa escolha evita que uma falha no envio bloqueie a checagem. Se a entrega precisar ser confiável,
gravaria uma outbox na mesma transação do incidente e usaria retries com identificação do evento.

## 8. Métricas e demonstração local

Contadores somam eventos ao longo do tempo. Cada worker expõe `netmon_checks_total` (tipo e resultado),
`netmon_discarded_results_total` e `netmon_webhooks_total` (resultado). O contador de checagens inclui
resultados descartados e falhas de aplicação. Reiniciar o processo reinicia seus contadores.
O histograma `netmon_check_duration_seconds` guarda a distribuição dos tempos por tipo, incluindo DNS,
sem o banco. Permite estimar percentis, como o p95.

Gauges representam valores que podem subir ou descer. A API calcula no banco, a cada coleta,
`netmon_assets` por estado (inclui desabilitados) e `netmon_open_incidents`. São valores do banco inteiro,
sem multiplicar pelo número de workers. Se o banco falhar, a API retorna 503. Os labels usam estados,
tipos e códigos fixos, evitando alta cardinalidade e dados de alvos.

O Compose roda um serviço falso em `demo/`, fora da imagem da aplicação, usando a biblioteca padrão.
Ele alterna respostas HTTP e recebe webhooks. Divide uma rede interna com o worker. `DEMO_SUBNET`
define a única rede privada liberada ao worker no Compose. Banco, API, Prometheus e Grafana ficam
fora dela. Se a sub-rede colidir com outra rede local, o operador pode trocar a variável.
`ALLOWED_PRIVATE_NETWORKS` do ambiente vale para a API no Compose.

O serviço `seed` cadastra pela API os exemplos com nomes ainda ausentes. O Prometheus descobre
réplicas do worker pelo DNS do Compose, na porta interna 9100. Fora do Compose, o worker expõe suas
métricas em `WORKER_METRICS_PORT` em todas as interfaces, sem autenticação. O Grafana tem seis painéis
provisionados. Não há alertas do Prometheus nem Alertmanager. `make scenario` verifica o ciclo em
um projeto separado, incluindo dados dos painéis. Fica fora de `make check` e do CI pelo tempo e
pelas imagens adicionais necessárias.
