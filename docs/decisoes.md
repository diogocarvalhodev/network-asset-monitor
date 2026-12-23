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
- Índice de `incident(asset_id)` para o delete em cascata não varrer a tabela: o índice único
  cobre só os incidentes abertos. A listagem ordena por `id` e usa a chave primária.

## 5. Proteção contra SSRF

O monitor acessa endereços que outra pessoa cadastrou. Sem proteção, alguém poderia usá-lo para
alcançar o que só o servidor enxerga: o banco, a rede interna ou o serviço de metadata da nuvem,
que entrega credenciais. Isso é SSRF (o servidor fazendo a requisição no lugar do atacante).

**Como funciona.** `app/checks/policy.py` é o único lugar que decide. Ele valida o formato do alvo,
resolve o nome, confere **todos** os endereços e devolve os IPs permitidos. A checagem conecta
nesses IPs, nunca no nome.

- **Um endereço ruim recusa o alvo inteiro.** Escolher só os bons deixaria o dono do DNS misturar
  um endereço interno na resposta e tentar de novo.
- **Sem segunda resolução.** Validar o nome e depois conectar pelo nome abre uma brecha: o DNS pode
  mudar entre os dois passos (DNS rebinding). Por isso a URL usada na conexão já leva o IP. O
  `Host`, o SNI e a verificação do certificado continuam com o nome original.
- **Só endereço público.** Também são recusadas as faixas IPv6 que podem carregar um IPv4 dentro
  (mapeado, NAT64, 6to4 e Teredo), pois esconderiam um endereço interno.
- **Sem redirect e sem proxy do ambiente.** O redirect levaria a um alvo que não foi validado; o
  proxy faria a conexão por nós, fora da política.

**Rede privada é escolha do operador.** `ALLOWED_PRIVATE_NETWORKS` libera sub-redes específicas
(RFC 1918 ou ULA). Valor inválido impede a API de subir. Loopback, link-local e metadata nunca são
liberados, e não existe opção para desligar a proteção.

**Custos e limites.**

- O prazo cobre DNS, conexão e resposta juntos. A latência também inclui o DNS e, no ping, o
  início do processo.
- O DNS roda em uma thread, para não travar o loop. No timeout a checagem termina, mas a thread só
  é liberada quando o sistema desiste da consulta.
- O httpx deixa o socket aberto quando é cancelado durante o handshake TLS. Um alvo lento de propósito
  acumularia conexões. Por isso a checagem guarda a conexão que abriu e a fecha sempre: em sucesso,
  erro, timeout ou cancelamento.
- Se a conexão falha em um IP, tenta o próximo já validado, dentro do mesmo prazo.
- A lista de endereços de metadata é mantida à mão. Ela só importa para os que ficam fora de
  link-local, como os do Azure, e para
  os que ficam em ULA, como os da AWS, do Google Cloud, da Oracle e da Scaleway.
- A política protege as conexões da aplicação. Em produção, um firewall de saída é a segunda camada.

## 6. Ping sem privilégio

O ping é o binário do sistema, chamado com lista de argumentos, sem shell e só com o IP validado.
Abrir socket ICMP no Python exigiria mais código e, em geral, mais permissão. Na imagem ele roda
como usuário comum. No timeout ou no cancelamento, o processo é encerrado.

## 7. PostgreSQL como fila e lease

O próprio cadastro indica quando cada ativo deve ser checado. Isso permite começar com um banco,
sem operar um broker e sem coordenar dois sistemas para agendar e gravar o resultado. Se a fila
passar a disputar recursos com as consultas ou exigir roteamento e prioridades mais elaboradas,
vale medir a carga e considerar um broker.

Cada worker busca apenas o número de ativos para o qual tem vagas livres. A transação usa
`FOR UPDATE SKIP LOCKED` para pular linhas que outro worker já travou, por ordem de atraso.
Grava um token UUID novo e um lease de 30 segundos e confirma a transação. A checagem de rede
tem prazo máximo de 10 segundos e acontece fora do banco, sem manter a trava.

Na aplicação, outra transação trava o ativo. Só depois da trava lê `clock_timestamp()` do
PostgreSQL e confere se o ativo continua habilitado, com o mesmo token e lease válido. Resultado,
estado, incidente, liberação do claim e agendamento são confirmados juntos. A próxima checagem
é marcada pelo instante da aplicação mais o intervalo configurado, evitando rajadas após atrasos.
Se o worker cair ou a checagem tiver um erro inesperado, outro worker pode assumir após o lease.
A checagem pode se repetir. Um resultado atrasado ou reaplicado é descartado, e os índices únicos
protegem também o histórico por tentativa e o incidente aberto por ativo.

O loop usa `asyncio` para as checagens e um executor próprio de threads (`run_in_executor`) para
o SQLAlchemy síncrono. O executor tem `WORKER_CONCURRENCY + 1` threads, o mesmo tamanho do pool
de conexões. Assim, consultas DNS presas no executor padrão do loop não bloqueiam o claim nem
a aplicação dos resultados. Muitas consultas presas ainda podem gerar `dns_timeout` em ativos
saudáveis cadastrados por nome, pois disputam as threads do DNS.

`WORKER_CONCURRENCY` (1 a 32, padrão 8) limita as checagens simultâneas por processo e
`WORKER_POLL_INTERVAL_S` (1 a 60, padrão 1) controla a pausa entre buscas. O acesso ao banco tem
prazos de 5 segundos para conexão, espera no pool e execução de cada instrução no servidor.
Para detectar perda da conexão TCP, o cliente configura keepalive após 5 segundos ociosos,
com 3 sondas a cada 2 segundos, e `tcp_user_timeout` de 10 segundos, quando suportados pelo
sistema operacional. Esses parâmetros ajudam a detectar uma interrupção da rede antes do
fim do lease. Se o servidor congelar com o TCP ainda respondendo, a consulta pode ficar presa,
pois o prazo da instrução depende do próprio PostgreSQL.

Quando detecta falha de banco, o worker registra um código e volta a buscar após a pausa.
Erros de aplicação deixam o lease disponível para expirar. Ao receber SIGTERM, o worker
encerra as buscas e dá até 15 segundos para as tarefas em andamento terminarem antes de
cancelá-las. Há um limite total de 20 segundos para a saída do processo, inclusive durante
o encerramento dos executores de DNS e banco, caso uma thread continue bloqueada.

## 8. API com uma chave

Há um operador só, então uma chave no cabeçalho `X-API-Key` basta; contas e tokens com expiração
seriam código sem uso aqui. Ela é comparada em tempo constante e a API não sobe sem uma chave de
pelo menos 16 caracteres. A checagem é um middleware com lista de exceções (`/health`, `/metrics` e a
documentação), então uma rota nova já nasce protegida. O tráfego é HTTP puro: fora da máquina
local, a chave só é segura atrás de TLS.

Os erros não devolvem a entrada recebida. No 422, `loc` repete só nomes de campos conhecidos e
índices (nome desconhecido vira `<unknown>`) e `msg` é um texto fixo. Um alvo recusado responde
422 com um código fixo. O cadastro só confere o que dispensa DNS; a decisão final continua sendo a
do worker, na conexão.

O log de acesso do Uvicorn é desligado pela própria aplicação ao subir, em qualquer forma de
iniciá-la, porque a URL pode trazer uma chave ou um alvo que o cliente pôs no lugar errado, mesmo
sem autenticação. Não há log substituto: perde-se o registro de quem chamou o quê. A garantia vale
para esta aplicação nas configurações normais; o nível `trace` do Uvicorn registra detalhes de
cada requisição e um proxy na frente tem o próprio log, que precisa ser configurado à parte.

## 9. Mudança de ativo com checagem em andamento

`PATCH` e `DELETE` travam a mesma linha que o worker trava para aplicar um resultado, então um
acontece depois do outro. Desativar ou trocar `kind`/`target` volta a `unknown`, apaga o claim e
fecha o incidente aberto na mesma transação: o resultado atrasado não encontra o token e é
descartado. Mudar nome, intervalo, prazo ou limiares mantém o claim. Consequência: uma checagem em
andamento grava com o prazo antigo e aplica os limiares novos.

## 10. Webhook de incidentes

`WEBHOOK_URL` é opcional, vem do ambiente e é validada na inicialização do worker. A validação de
DNS acontece a cada aviso, com a mesma política e conexão HTTP por IP validado das checagens.
O nome original continua no cabeçalho Host e na validação TLS. Todos os endereços da resposta
DNS precisam ser permitidos. Usa-se o primeiro deles para uma única tentativa de POST, sem
redirect, proxy ou leitura do corpo de resposta.
O prazo de 5 segundos inclui DNS, conexão e recebimento dos cabeçalhos. Só 2xx conta como sucesso.

Após confirmar a transação, o resultado da aplicação traz os dados do incidente aberto ou
recuperado. O worker coloca o evento em uma fila de memória (64 avisos pendentes por processo),
atendida por dois consumidores que não ocupam vagas de checagem. Uma fila cheia descarta o
evento imediatamente. O JSON leva o tipo do evento, os IDs do incidente e do ativo, o nome do
ativo, a data UTC da transição e o código do motivo. O motivo de recuperação é `recovered`.
O alvo não integra o JSON. O fechamento administrativo via API não produz aviso.

O aviso é de melhor esforço. Pode se perder por fila cheia, falha de DNS ou conexão, recusa
da política, timeout, resposta diferente de 2xx, erro inesperado ou saída do processo.
O destinatário pode ter recebido um evento cujo prazo expirou antes da resposta. Dois
consumidores podem entregar eventos fora da ordem de aplicação. Não há persistência,
confirmação de entrega ou nova tentativa. Um resultado descartado pelo lease não produz aviso.
Uma aplicação que termina após a drenagem pode confirmar o incidente sem aviso nem métrica.

As consultas de DNS do webhook têm executor exclusivo de duas threads. Mesmo após timeout,
cada consulta retém sua vaga até o retorno do resolvedor do sistema. Isso limita o trabalho
pendente e evita disputar o executor das checagens. Ao encerrar, o worker dá o mesmo prazo de
15 segundos às checagens e aos avisos. Os eventos restantes são descartados e registrados.
O watchdog de 20 segundos também cobre o encerramento do executor do webhook.

## 11. Métricas

Cada processo worker mantém seu próprio registro Prometheus, exposto em `WORKER_METRICS_PORT`
(padrão 9100). No Compose, a porta é acessível pela rede interna, sem publicação no host.
Fora do Compose, a porta de métricas do worker escuta em todas as interfaces, sem autenticação.

- `netmon_checks_total{kind,result}` conta os resultados de checagem após a tentativa de
  aplicação (inclusive descartes e falhas de aplicação), com resultado `success` ou `failure`.
  `netmon_check_duration_seconds{kind}` mede o tempo da checagem, incluindo DNS, sem o banco.
- `netmon_discarded_results_total` conta os descartes pela fila.
- `netmon_webhooks_total{result}` conta os resultados dos avisos, inclusive perdas por fila
  cheia e encerramento. Os valores dos labels são códigos fixos.

`GET /metrics` da API é público e calcula `netmon_assets{state}` (todos os ativos, inclusive
desabilitados) e `netmon_open_incidents` no PostgreSQL a cada coleta, usando a mesma transação
de leitura das outras consultas. Esses gauges representam o banco inteiro e não se multiplicam
pelo número de workers. Todos os estados aparecem, inclusive com valor zero. Se o banco estiver
indisponível, a API retorna 503 com mensagem genérica. Nenhuma métrica usa IDs, nomes, alvos ou
texto livre como label.

## 12. Demonstração no Compose

O serviço falso alterna sozinho entre saudável e com erro, usa só a biblioteca padrão e fica em
`demo/`, fora da aplicação e da imagem dela. Ele e o worker dividem uma rede interna com sub-rede
fixa (`DEMO_SUBNET`), a única que o worker recebe em `ALLOWED_PRIVATE_NETWORKS`. Banco, API,
Prometheus e Grafana ficam fora dela, então um ativo apontado para eles continua recusado. O custo
é que a sub-rede pode colidir com uma rede da máquina; nesse caso, basta trocar a variável. No
Compose, `ALLOWED_PRIVATE_NETWORKS` do ambiente vale só para a API: o worker usa a sub-rede da
demonstração.

Os ativos de exemplo são criados pela própria API, por um serviço que roda uma vez e compara
nomes antes de criar. O Prometheus descobre as réplicas do worker pelo DNS do Compose. Não há
alertas nem Alertmanager. O cenário automatizado (`make scenario`) fica fora do `make check` e do
CI porque demora e depende de baixar imagens.
