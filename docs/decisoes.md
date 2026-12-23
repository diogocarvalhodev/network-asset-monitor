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
