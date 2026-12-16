# Validação ponta a ponta, resiliência e latência (T20)

Código: `Demo/validation.py` (medição, só leitura) e `Demo/resilience.py` (falhas provocadas num stack descartável). Testes: `Demo/tests/test_validation.py` e `Demo/tests/test_resilience.py`, sem Docker nem rede.

Critério da T20: *medir p95 desde ingestão até previsão (meta ≤ 30 s), freshness e recuperação após timeout/restart; testar persistência, quotas e segredos fora do Git; guardar logs.*

Requisitos cobertos:
- NFR-01: latência;
- NFR-02: configuração fora do código;
- NFR-03: erros registados e recuperação sozinha;
- NFR-05 e CON-01: licenças, dados pessoais e limites das APIs.

São dois scripts porque um só lê e o outro estraga de propósito:
- `validation.py` mede o stack em uso e não lhe muda nada;
- `resilience.py` provoca falhas, mas só num stack de teste criado para isso e apagado no fim.

**Na VM, a medição operacional de 15/12 cumpriu o NFR-01 e os nove cenários de resiliência passaram na madrugada de 16/12 (§7.0).** As secções 7.1 e 7.2 são do ensaio de 08/12/2026 **em SQLite**, antes da migração T05. As tabelas de cenários com locks SQLite são históricas; no Compose PostgreSQL o cenário `postgres_stop` substitui esses locks. A sonda liga-se à rede descartável do projeto de testes. Os resultados PostgreSQL de persistência/reconexão já observados estão em `docs/persistencia.md`, com a bateria automatizada de 12/12 (9/9).

## 1. Como correr

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/validation.py --out-dir reports      # 2–3 min, só leitura
python Demo/resilience.py --out-dir reports      # ~10 min, stack descartável iacd-test
python Demo/resilience.py --scenarios api_stop,worker_restart --no-save
```

**`validation.py`**
- Lê o projeto Compose por dentro dos contentores: `docker compose exec -T <serviço> python -`, com um script no stdin que abre o backend configurado só para leitura (PostgreSQL ou SQLite) e devolve JSON.
  - Não copia ficheiros nem bases: as previsões crescem ~450 MB por dia (medido em SQLite, antes da T05).
  - A consulta às previsões das últimas 24 h demora ~1 s; as escritas da API esperam até 5 s, por isso não ficam bloqueadas.
- Lê também a base do coletor do PC (`IACD_DATA_DIR`), só leitura, para as quotas.
- **Opções:**
  - `--hours` (24): janela; a API guarda as previsões 24 h;
  - `--probe-s` (120): duração da amostragem da API; `-1` salta-a;
  - `--predictions-db FICHEIRO`: uma cópia local em vez do contentor;
  - `--host-db` / `--no-host-db`, `--project`, `--api-url`, `--repo`.
- **Saída:** `validation_<carimbo>.md` (em português), `.json` e `_logs.txt` em `IACD_DATA_DIR/reports/`, ou em `--out-dir`. `--no-save` só imprime.

**`resilience.py`**
- **Segurança:**
  - recusa o projeto `iacd`;
  - usa o projeto `iacd-test`, com volume e rede próprios, e a API em 127.0.0.1:8001;
  - usa as imagens já construídas (`--no-build`) e nunca arranca o `countdown`;
  - recusa começar se `iacd-test` já existir (`--reuse` para o aproveitar);
  - no fim apaga o projeto e o volume (`down -v`), mesmo depois de um erro; `--keep` guarda-os.
- **Arranque:**
  - copia para o volume o par de modelos de produção mais recente e o histórico dele, de `IACD_DATA_DIR/models` (o mesmo critério do worker);
  - espera que os três serviços fiquem saudáveis e com previsões, e só então começa os cenários.
- **Chave interna:** o stack de teste recebe uma `INTERNAL_API_KEY` aleatória, que não é mostrada nem guardada. Assim o cenário `auth` testa a recusa sem chave, seja qual for o valor no `.env`.
- **Amostragem:**
  - Um contentor de sonda, sem rede, monta o volume de teste. A cada ~3 s lê, só para leitura, o último pedido ao BODS, a última previsão, as contagens e o `worker_status.json`. Do PC lê-se o `/health` e o `docker compose ps`.
  - Os relógios do PC e da VM do Docker diferem algumas centenas de ms; a diferença é medida e descontada.
- **Saída:** `resilience_<carimbo>.md`, `.json` e `_logs.txt`, com os logs dos contentores de cada cenário.
- Os ficheiros de logs dos dois scripts passam por um filtro que apaga as chaves (as do `.env` e qualquer `api_key=…` ou `token …`).

## 2. Medição (`validation.py`)

### 2.1 Latência (NFR-01)

- **Uma execução = um relato GPS previsto.** O worker prevê de uma vez todas as paragens à frente do autocarro; cada relato conta uma vez.
- **O relógio começa no fetch:** `fetched_at` é a hora a que o coletor iniciou o pedido ao BODS que trouxe o relato. Se o mesmo relato vier em vários pedidos, conta o primeiro.
- **O relógio pára quando a API grava a previsão** (`predicted_at`).
- Pelo meio:
  - o pedido ao BODS;
  - a espera pelo ciclo do worker (10 s);
  - o matching, as features e os modelos;
  - o POST e a gravação.
- **Meta:** p95 ≤ 30 s, sobre todas as execuções da janela, sem excluir nenhuma.
- Também se mede desde a hora GPS do relato (`recorded_at`). Os ~27 s que o BODS demora a publicar um relato ficam fora do controlo do sistema (`docs/cobertura_dados.md`).
- **Por linha e por hora:** p50, p95, p99, máximo e a percentagem ≤ 30 s.
- **Episódios:** envios com algum relato acima de 30 s, juntos quando estão a menos de 5 min uns dos outros.
  - A causa provável é um arranque do worker ou da API nos 5 min anteriores, tirado dos logs dos contentores (`docker compose logs --timestamps`).
  - Depois de um arranque, o worker envia no primeiro ciclo os relatos dos últimos 300 s (`docs/servico_inferencia.md` §5), e esses ultrapassam os 30 s.
- **Intervalos sem envios** de mais de 5 min: o worker esteve parado, ou não havia autocarros a circular. O relatório diz durante quanto tempo houve envios na janela.

### 2.2 Frescura

- **Na base de dados:** o intervalo entre previsões seguidas do mesmo autocarro. Só contam os intervalos ≤ 300 s; os maiores são pausas.
- **Na API:** durante `--probe-s`, a cada 10 s, `GET /predictions/latest` e `/vehicles` no porto do PC. Mede:
  - a idade das previsões servidas (agora − `predicted_at`);
  - a idade da posição GPS por trás delas;
  - a percentagem dos autocarros ativos (sinal ≤ 300 s) com uma previsão atual. Os que não têm estão parados no terminal ou fora do percurso, e o worker não os prevê (`docs/servico_inferencia.md` §3).

### 2.3 Estado e logs

- O estado de cada serviço vem do `docker compose ps`, e o último ciclo do `worker_status.json`.
- O `_logs.txt` guarda, por serviço, as linhas de arranque, avisos e erros da janela e as últimas 20 linhas.

## 3. Falhas provocadas (`resilience.py`)

Cada cenário corre sobre o stack de teste já pronto: saudável e com uma previsão nos últimos 90 s.

| Cenário | Falha | Esperado |
| :--- | :--- | :--- |
| `auth` | `POST /predictions/batch` sem `X-API-Key` e com uma chave errada | 401 nos dois; os envios do worker, com a chave certa, continuam |
| `api_stop` | API parada 60 s (`docker compose stop api`), depois `start` | worker em `api_error`; o coletor não é afetado; as previsões voltam sozinhas; nada se perde |
| `api_pause` | API congelada 40 s (`docker compose pause`): o envio do worker esgota o timeout de 10 s | `ReadTimeout` registado, estado `api_error`, recuperação depois do `unpause` |
| `worker_restart` | `docker compose restart worker` | o primeiro ciclo envia os relatos dos últimos 300 s (latência de arranque); depois, o ritmo normal |
| `collector_exit` | o processo do coletor termina sozinho (SIGINT ao PID 1, de dentro) | a política `restart: unless-stopped` reinicia-o; a topologia e os pedidos ao BODS retomam |
| `collector_network` | coletor sem rede 60 s (`docker network disconnect`), depois ligado de novo | erros de rede no log (NFR-03); o worker fica sem relatos novos; tudo retoma |
| `db_lock_short` | `bus_data.db` bloqueada 15 s (`BEGIN EXCLUSIVE`, a partir da sonda) | absorvido pelo busy timeout de 30 s: nenhum erro |
| `db_lock_long` | `bus_data.db` bloqueada 45 s | erro em quem esperar mais do que o busy timeout de 30 s: o worker (`db_error`); o coletor (`poll cycle failed`) só se o pedido dele calhar no início do bloqueio. Recuperação quando o bloqueio acaba |
| `postgres_stop` | só PostgreSQL (T05): `docker compose stop postgres` durante 45 s, depois `up -d --wait` | erros de BD nos clientes e `/health` com 503 (`db_unavailable`) durante a falha; coletor, worker e API voltam a ligar sozinhos, sem reinício dos contentores; nada se perde |
| `config` | API recriada com `ALERT_RISK_MEDIUM=0.40`, depois com o valor do `.env` | o `/health` mostra 0,40 e depois o valor original, sem mudar código (NFR-02) |
| `persistence` | `docker compose down` (volume mantido), depois `up -d` | contagens iguais ou maiores; os ficheiros dos modelos continuam no volume e o worker novo carrega-os, sem nova cópia |

**Medidas, a partir do fim da falha:**
- *API*: o `/health` responde 200;
- *BODS*: o primeiro pedido ao BODS iniciado depois (`fetched_at`);
- *previsão*: a primeira previsão gravada depois (`predicted_at`);
- *saudáveis*: os três serviços `healthy` no Docker.

BODS e previsão vêm das horas guardadas nas bases de dados. API e saudáveis vêm das amostras, com resolução de ~3 s. O coletor pede a cada 25 s e o worker corre a cada 10 s: mesmo uma recuperação imediata pode mostrar até ~25 s no BODS e ~35 s na previsão.

**Passa** quando:
- há uma previsão nova em ≤ 120 s;
- os serviços ficam saudáveis em ≤ 180 s;
- e a verificação própria do cenário passa:
  - `auth`: os dois 401;
  - `collector_exit`: reinício pelo Docker;
  - `db_lock_short`: nenhum erro;
  - `postgres_stop`: nenhuma contagem desce (as de antes vêm da última amostra que as leu) e o Docker não reiniciou o coletor, o worker nem a API;
  - `config`: o valor aplicado e reposto;
  - `persistence`: nenhuma contagem desce, e os modelos ficam no volume e são carregados de novo.

Quando o comportamento esperado não aparece mas o stack recupera (por exemplo, o worker sem relatos novos durante a falha e por isso sem erro), o resultado é «aviso».

## 4. Quotas das APIs (CON-01)

| Fonte | Limite publicado | Uso do sistema |
| :--- | :--- | :--- |
| BODS (SIRI-VM) | no máximo um pedido a cada 5 s por consumidor (GOV.UK, «Technical guidance: SIRI-VM», secção «Consumer rate limit») | um pedido a cada 25 s por coletor; dois coletores com a mesma chave no ensaio de 08/12 |
| TfL Unified API | 500 pedidos/min com chave (FAQ do portal da API); 50 pedidos/min sem chave (fórum técnico da TfL) | sem chave: Countdown um pedido a cada 30 s para as três linhas, disrupções um por linha a cada 300 s, topologia 6 pedidos por arranque do coletor |

- O `validation.py` mede os pedidos ao BODS de cada coletor: o do PC, na sua base de dados, e o do Compose, no volume. Mede também o ritmo combinado e quantos pedidos ficam a menos de 5 s do anterior.
- Os pedidos à TfL contam-se pelas linhas de `raw_payloads` do PC (com `--no-host-db`, as do stack). O Countdown só conta se houver respostas suas na janela: na VM não corre, e o relatório diz «Countdown inativo» (t20.2).
- Os erros HTTP e de rede do BODS contam-se no log do coletor do Compose. O log do coletor do PC fica na janela do PowerShell e não é guardado.
- **Dois coletores em fase no ensaio de 08/12.** Cada um pede a cada 25 s, mas não estão coordenados. Quando ficam em fase, fazem dois pedidos com poucos segundos de intervalo, abaixo dos 5 s pedidos pelo BODS (43% dos pedidos no ensaio). No log do coletor do Compose não há nenhuma resposta 429. Acaba no congelamento dos dados de treino (fim de 13/12), quando o coletor do PC pára e fica só o do stack.
- **Intervalos configuráveis (NFR-02):** `BODS_POLL_INTERVAL_S` (25 s, mínimo 10), `COUNTDOWN_INTERVAL_S` (30 s, mínimo 10) e `DISRUPTIONS_INTERVAL_S` (300 s, mínimo 60). Abaixo do mínimo, o script não arranca: sai com código 2 e uma mensagem.

## 5. Licenças e dados pessoais (NFR-05)

- **TfL:** dados abertos da TfL, com a atribuição «Powered by TfL Open Data» e a declaração do Ordnance Survey (OS) «Contains OS data © Crown copyright and database rights 2016». A redação vem dos resultados de pesquisa sobre os termos da TfL; a página dos termos não abriu na verificação automática e deve confirmar-se antes da entrega.
- **BODS:** dados publicados pelo Department for Transport ao abrigo da Open Government Licence v3.0, com a atribuição «Contains public sector information licensed under the Open Government Licence v3.0».
- As duas atribuições estão no rodapé do dashboard (`Api_service/app/static/dashboard.html`).
- **Dados pessoais:** não há.
  - Guardam-se posições GPS públicas de autocarros, referências de frota (`vehicle_ref`, a matrícula ou o número do veículo), linhas e paragens.
  - Não há dados de motoristas nem de passageiros.
  - Os logs têm só endereços IP internos do Docker e de 127.0.0.1.

## 6. Segredos e configuração externa (NFR-02)

**Segredos** (o `validation.py` nunca escreve um valor secreto, só contagens e «definida» ou «vazia»):
- o `.env` não é seguido pelo Git e está no `.gitignore` (`git check-ignore`);
- o `.env.example` tem as chaves vazias;
- a chave BODS do `.env` não aparece em nenhum ficheiro seguido. A procura é feita em Python sobre `git ls-files`, por isso a chave nunca passa numa linha de comandos;
- conta os commits do histórico (todos os ramos, com merges) cujo diff acrescenta ou remove a chave BODS;
- procura em ficheiros seguidos valores com aspeto de chave (`key|token|secret|password = <16+ caracteres>`);
- diz se a `INTERNAL_API_KEY` está definida ou vazia.

**Configuração fora do código:**

| Definição | Onde | Por omissão |
| :--- | :--- | :--- |
| `BODS_API_KEY` | `.env` → coletor (no PC, variável de ambiente) | obrigatória |
| `INTERNAL_API_KEY` | `.env` → API e worker | vazia (POST aberto, só em 127.0.0.1) |
| `API_PORT` | `.env` | 8000 |
| `BODS_POLL_INTERVAL_S`, `COUNTDOWN_INTERVAL_S`, `DISRUPTIONS_INTERVAL_S` | `.env` → coletor e Countdown | 25, 30 e 300 s |
| `COLLECTOR_RAW`, `COUNTDOWN_RAW` | `.env` | `none`, `gzip` |
| `WORKER_INTERVAL_S` | `.env` → worker | 10 s |
| Modelos | pasta `/data/models` do volume (worker `--models-dir`, `--eta-model`, `--risk-model`) | o par de produção mais recente, trocado sem reinício |
| `ALERT_RISK_MEDIUM`, `ALERT_RISK_HIGH`, `ALERT_CLEAR_MARGIN`, `ALERT_EXPIRE_S` | `.env` → API | 0,50, 0,75, 0,05 e 300 s |
| `ALERT_LOW_SPEED_KMH`, `ALERT_MIN_SEGMENT_DELAY_S`, `ALERT_HEADWAY_RATIO` | `.env` → API | 8 km/h, 60 s, 1,5 |
| `PREDICTION_MAX_AGE_S`, `PREDICTIONS_RETENTION_H` | `.env` → API | 300 s, 24 h |
| `USE_MOCK_DATA` | `.env` → API | `false` |
| `IACD_DATA_DIR` | variável de ambiente (PC) | `Demo/data` |

O relatório do `validation.py` lista as definições de cada serviço tal como o `docker compose config` as resolve. O cenário `config` do `resilience.py` mostra uma mudança aplicada sem tocar no código.

## 7. Resultados

A secção 7.0 é a medição final, na VM. As secções 7.1 e 7.2 são do ensaio de 08/12/2026, em SQLite, e ficam como comparação.

### 7.0 Medição final na VM e resiliência (15–16/12/2026)

Na noite de 15/12, o `validation.py` t20.2 mediu o Compose operacional `iacd` com PostgreSQL 17, os modelos finais ETA e risco de 14/12 e os limiares 0,27 e 0,46. A janela decorreu entre as 23:53:20 UTC de 14/12 e as 23:53:11 UTC de 15/12, **23 h 59 min 51 s**. O worker manteve-se sem reinícios. O JSON contabiliza **57 692 relatos e 868 747 previsões** em 3 282 ciclos. A consulta SQL complementar da sessão original registou **865 534 previsões**. A consulta e a saída original não acompanham a exportação e a diferença de 3 213 permanece por reconciliar. [Medição operacional](../reports/t20/final/validation/validation_20261215T235520Z.sanitized.json).

**NFR-01 cumprido.** Da recolha à gravação, o p50 foi 6,7004 s, o **p95 10,3955 s** (meta ≤30 s), o p99 10,9028 s e o máximo 50,9248 s. Ficaram dentro de 30 s 99,688% dos relatos. Os 180 relatos acima de 30 s distribuíram-se por 13 episódios de causa indeterminada. Os excertos disponíveis não têm linhas nos 120 s anteriores ou posteriores a esses episódios. O p95 histórico foi 8,1 s em SQLite (§7.1) e 9,45 s no Compose preliminar (§7.3). [Episódios e correlação com os logs](../reports/t20/final/validation/episodes_and_logs.summary.json).

| Linha | Relatos | Recolha → gravação p50 (s) | p95 (s) | Máximo (s) | Em ≤30 s |
|---|---:|---:|---:|---:|---:|
| 38 | 13 523 | 6,6929 | 10,3316 | 40,0984 | 99,719% |
| 73 | 22 949 | 6,7239 | 10,3977 | 40,0996 | 99,699% |
| 158 | 21 220 | 6,6945 | 10,5047 | 50,9248 | 99,656% |

**Frescura e cobertura live.** Nas 12 amostras da API, 309 de 327 ocorrências de veículos ativos tinham previsão (94,495%). A idade das previsões servidas teve p50 de 28,6 s, p95 de 154,94 s e máximo de 290,4 s. A idade GPS correspondente teve p50 de 62,18 s, p95 de 182,89 s e máximo de 324,43 s. Na janela operacional, o coletor registou 3 458 payloads BODS (2,398/min), intervalo mínimo de 24,999 s, zero intervalos abaixo de 5 s e zero erros de coletor nos logs analisados. O Countdown estava inativo e o JSON contabilizou zero chamadas TfL. [Síntese e métricas detalhadas](../reports/t20/final/README.md).

#### Resiliência na madrugada de 16/12

O `resilience.py` t20.2 executou **9/9 cenários com aprovação** no Compose isolado `iacd-test`, com PostgreSQL 17 e os modelos finais. A execução durou 13 minutos, com arranque a frio de 226,1 s. Antes dos cenários, a equipa corrigiu as permissões de 0600 para 0644 apenas nos cinco artefactos do volume descartável. Os critérios de aprovação eram uma nova previsão em ≤120 s, serviços saudáveis em ≤180 s e as verificações próprias de cada falha (§3). [Resultados por cenário](../reports/t20/final/resilience/resilience_20261216T003117Z.sanitized.json) e [permissões no arranque](../reports/t20/final/resilience/model_access_correction.sanitized.json).

| Cenário | Falha (s) | API (s) | Serviços saudáveis (s) | BODS (s) | Previsões (s) | p95 do primeiro ciclo (s) |
|---|---:|---:|---:|---:|---:|---:|
| auth | 0,0 | 0,9 | 0,9 | 16,4 | 19,5 | 3,0 |
| api_stop | 60,2 | 3,0 | 6,0 | 3,5 | 11,6 | 8,0 |
| api_pause | 40,1 | 1,9 | 31,9 | 17,4 | 0,2 | 8,0 |
| worker_restart | 0,8 | 2,0 | 5,0 | 0,6 | 3,1 | 62,0 |
| collector_exit | 0,5 | 0,4 | 6,4 | 9,7 | 18,4 | 9,0 |
| collector_network | 60,1 | 3,0 | 3,0 | 97,3 | 101,0 | 4,0 |
| postgres_stop | 50,8 | 2,5 | 2,5 | 9,8 | 18,5 | 9,0 |
| config | 7,1 | 1,8 | 4,8 | 23,2 | 1,8 | 4,0 |
| persistence | 14,1 | 0,5 | 6,5 | 4,2 | 2,2 | 153,0 |

A recuperação mais demorada das previsões ocorreu em `collector_network` (101,0 s) e a dos serviços em `api_pause` (31,9 s). O primeiro ciclo após `worker_restart` teve p95 de 62 s e após `persistence`, 153 s. A meta operacional de p95 ≤30 s aplica-se ao conjunto de relatos da janela operacional de quase 24 h. Os excertos mostram os erros esperados das falhas provocadas, incluindo HTTP 401, recusa de ligação, timeout de leitura, falhas de resolução de nome, HTTP 503 e erros de base de dados. Não se identificaram erros inesperados nos excertos disponíveis. [Resumo dos logs](../reports/t20/final/resilience/resilience_logs.summary.json).

**Persistência.** As observações passaram de 1 404 para 1 467, as previsões de 1 484 para 1 875 e os alertas mantiveram-se em 3. As coortes anteriores de observações e previsões conservaram contagens, limites de IDs e digests. Para os alertas verificou-se a contagem. Os cinco SHA-256 dos modelos e histórico coincidiram. Após `persistence` foram gravadas 391 novas previsões reais com o par final. [Coortes antes do ensaio](../reports/t20/final/resilience/persistence_sql_before.json) e [verificação após recuperação](../reports/t20/final/resilience/complementar.sanitized.json).

**Quota BODS durante as falhas.** O coletor operacional esteve parado 823,855 s. Decorreram 6,000128 s entre a paragem e o lançamento do teste, e 6,173805 s entre a quiescência do coletor de teste e a retoma operacional. O coletor de teste guardou 23 payloads, com intervalo mínimo de 22,841 s e zero intervalos observados abaixo de 5 s. A referência automática ao «terceiro cliente» descreve a configuração histórica do PC. Na execução definitiva, os dois coletores Compose alternaram. A ausência de consumidores externos foi assumida com base no congelamento comunicado pela equipa. A medição cobre os payloads persistidos e os excertos disponíveis. [Cronologia](../reports/t20/final/resilience/execution.json) e [pressuposto sobre consumidores externos](../reports/t20/final/resilience/preflight_reconfirmado.sanitized.json).

**Retoma operacional.** API, worker e PostgreSQL conservaram ID, imagem, instante de arranque e contagem de reinícios. O coletor retomou com o mesmo ID e novo `StartedAt`. Os quatro serviços estavam saudáveis, o worker tinha `RestartCount=0` e registaram-se 304 novas previsões reais após a retoma. Os nove recursos Kubernetes observados conservaram identidade e réplicas ou fase. Os recursos de teste foram removidos e a porta 8001 ficou livre. [Pós-verificação](../reports/t20/final/resilience/postflight.sanitized.json).

**Âmbito da revisão de código.** A VM executou a T20 no checkout `620c5c7`. Até `bcee00f`, as alterações executáveis limitaram-se ao HTML/JavaScript do dashboard, à correção do PSI para valores repetidos em `Demo/drift.py` (t22.2) e ao respetivo teste unitário. O Compose invoca `worker.py`, que não depende do cálculo de drift. Os restantes ficheiros são documentação e relatórios. Os oito commits preservam o código e a configuração exercitados pelos nove cenários, pelo que a bateria mantém-se aplicável. A remoção do cartão de meteorologia e do pedido a `/weather` descreve o dashboard no repositório. A T20 usou a imagem da API já implantada na VM.

### 7.1 Medição (`validation_20261208T003505Z`, 00:35 UTC, janela de 24 h)

- **NFR-01, cumprido:** fetch → previsão gravada com p50 7,5 s, p95 8,1 s e p99 22,6 s; 99,48% dos 3 258 relatos em ≤ 30 s. As três linhas ficaram todas com p95 8,1 s.
  - O worker enviou durante 2,0 h da janela: esteve parado de 07/12 15:19 a 22:38 (7,3 h sem envios).
  - Um episódio acima de 30 s: o primeiro ciclo depois do arranque do worker às 22:38:29, com 17 de 28 relatos acima de 30 s e máximo de 219,7 s.
- **Hora GPS → previsão gravada:** p50 34,6 s, p95 49,5 s.
- **Frescura:**
  - A previsão de cada autocarro renova-se a cada 50 s (p50), o ritmo dos relatos GPS.
  - Na API (12 amostras): idade das previsões servidas p50 33,0 s, p95 242,8 s, máximo 292,5 s. As mais velhas são de autocarros que deixaram de enviar relatos (fim da viagem): a API mostra a última previsão de cada autocarro até 300 s (`PREDICTION_MAX_AGE_S`).
  - Autocarros ativos com previsão: 90%.
- **Quotas:**
  - BODS: 4,74 pedidos/min dos dois coletores; 43,2% a menos de 5 s do anterior (secção 4).
  - TfL: 2,6 pedidos/min, 5% do limite sem chave.
  - Erros no log do coletor do Compose: 14 erros de rede no pedido ao BODS, de 07/12 20:15:56 a 20:22:47 (o corte de energia de 07/12). O coletor registou-os e retomou sozinho (NFR-03).
- **Segredos:**
  - `.env` ignorado e não seguido; `.env.example` com as chaves vazias.
  - Chave BODS em 0 dos 81 ficheiros seguidos; 0 valores com aspeto de chave.
  - Commits do histórico com a chave: 7 (secção 8).
  - `INTERNAL_API_KEY` vazia no `.env` real.

### 7.2 Falhas provocadas (`resilience_20261208T004131Z`, 00:32–00:41 UTC)

Os dez cenários passaram. O stack de teste, com o volume vazio, ficou pronto (saudável e a prever) 18 s depois do arranque. A execução demorou 9 min. Tempos em segundos depois do fim da falha:

| Cenário | Falha | API | BODS | Previsão | Saudáveis | O que se viu |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `auth` | — | 1 | 12 | 22 | 1 | HTTP 401 sem chave e com uma chave errada; os envios do worker, com a chave, continuaram |
| `api_stop` | 61 s | 1 | 19 | 29 | 7 | worker em `api_error` (3 erros de ligação no log); o coletor continuou a pedir ao BODS; previsões 361 → 591 |
| `api_pause` | 40 s | 3 | 15 | 20 | 30 | `ReadTimeout` do worker aos 10 s, estado `api_error`; o Docker deu a API como saudável 30 s depois do `unpause` (health check a cada 30 s) |
| `worker_restart` | 1 s | 3 | 1 | 2 | 6 | o primeiro ciclo enviou os relatos dos últimos 300 s: fetch → envio p50 26 s, p95 61 s; depois o normal |
| `collector_exit` | 1 s | 3 | 2 | 6 | 6 | o Docker reiniciou o coletor (`RestartCount` 0 → 1), sem erros |
| `collector_network` | 60 s | 1 | 25 | 29 | 1 | 3 erros de rede no log do coletor (`NameResolution`), nenhum pedido ao BODS durante a falha; o worker ficou sem relatos novos |
| `db_lock_short` | 15 s | 1 | 21 | 10 | 1 | nenhum erro: o coletor e o worker esperaram pelo bloqueio |
| `db_lock_long` | 45 s | 1 | 0 | 4 | 1 | worker `db_error` depois de esperar 30 s; o coletor esperou e gravou sem erro |
| `config` | 8 s | 2 | 2 | 12 | 5 | `/health` mostrou 0,40 e depois 0,50 outra vez |
| `persistence` | 8 s | 1 | 20 | 2 | 7 | previsões 1 982 → 2 327 e observações 1 020 → 1 140; os 5 ficheiros dos modelos ficaram no volume e o worker novo carregou-os; primeiro ciclo p95 88 s |

- **Previsões:** voltaram sempre em ≤ 29 s. Esse tempo é sobretudo o ritmo do coletor (25 s) e do worker (10 s).
- **Saúde:** os serviços ficaram saudáveis em ≤ 30 s.
- **Contagens:** nenhuma desceu em nenhum cenário.
- **Latência de arranque:** a do primeiro ciclo depois de um arranque (p95 61–88 s) é a mesma do episódio de 07/12 22:38 na secção 7.1. Num arranque, um p95 acima de 30 s nesse ciclo é esperado.
- **Depois deste ensaio:** «durante a falha» passou a ir de quando a falha fica aplicada até quando se começa a desfazê-la. O `stop`, o `pause` e o `disconnect` demoram alguns segundos a aplicar-se; o `unpause` devolve o controlo ~1 s depois de a API retomar. Antes, uma previsão gravada nesses segundos contava como «durante a falha» (aconteceu no `api_pause`, com o envio que o worker tinha deixado pendente). Os tempos de recuperação continuam a contar do fim do comando que desfaz a falha.
- **Ensaio na VM (12/12, t20.1) e correções t20.2:** 8/9 cenários OK. O `persistence` falhou por um falso negativo: a última sonda antes do `down` já tinha falhado, sem lista de modelos, e o script tomou-a como «0 ficheiros antes», embora os 5 ficheiros estivessem no volume depois e o worker novo os tivesse carregado. Agora usa a última sonda que leu a lista. O `validation.py` contava 2 pedidos/min de Countdown na VM, onde não corre; agora só conta se houver respostas na janela.

### 7.3 Validação operacional preliminar na VM do DEI — 14/12/2026

O `validation.py` t20.2 mediu o Compose operacional `iacd` com PostgreSQL 17 e o par preliminar de 06/12, `eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z`. A primeira previsão da janela data de **13/12 às 03:03:18 UTC** e a última de **14/12 às 03:01:39 UTC**, num total efetivo de **23,97 h**. [JSON da medição](../reports/t20/preliminary/validation_20261214T030339Z.json) e [relatório reconstruído a partir do JSON](../reports/t20/preliminary/validation_20261214T030339Z.md).

| Latência desde o fetch até à previsão gravada, por relato | Resultado |
|---|---:|
| Relatos analisados | 38 939 |
| p50 | 8,98 s |
| p95 (meta ≤ 30 s) | 9,45 s |
| Máximo | 84,28 s |
| Relatos acima de 30 s | 1 |

**Frescura e cobertura live.** Entre as 03:01:41 e as 03:03:33 UTC de 14/12, a API respondeu a 12 amostras sem erros. Das 32 observações de autocarros ativos somadas ao longo dessas amostras, 31 tinham previsão (**96,88%**). Um veículo pode contar em várias amostras. A idade das previsões foi de 13,30 s no p50 e 47,55 s no p95. A idade GPS foi de 74,74 s no p95. Esta cobertura refere-se ao intervalo da sonda.

**BODS e Countdown.** Um collector guardou 3 460 payloads BODS, a 2,40/min. O menor intervalo observado foi de 24,999 s e houve zero intervalos abaixo de 5 s. Os logs analisados registaram zero erros BODS. A série abrange os payloads persistidos por esse collector e a análise de erros abrange os logs disponíveis. O cumprimento global das quotas, incluindo tentativas falhadas e outros consumidores, fica fora desta medição. O Countdown estava desativado e o relatório contabilizou zero pedidos/min. O ficheiro de logs publicado contém apenas contagens e categorias sanitizadas. [Resumo dos logs](../reports/t20/preliminary/validation_20261214T030339Z_logs.txt).

**Estado operacional.** O preflight confirmou por comparação que `INTERNAL_API_KEY` estava definida e coincidia entre API, worker e configuração. Os quatro contentores mantiveram identidade, arranque e contagem de reinícios, e o estado Kubernetes coincidiu antes e depois. A execução terminou com código zero, sem alterações operacionais nem recursos `iacd-test`. [Preflight](../reports/t20/preliminary/preflight.json) e [postflight](../reports/t20/preliminary/postflight.json).

**Resiliência e validação definitiva.** Em 12/12, passaram 8 dos 9 cenários reais na VM. A versão t20.2 integrou as correções de persistência e Countdown descritas na secção 7.2. A sessão Codex anterior registou **44/44 testes unitários aprovados** (23 de resiliência e 21 de validação), incluindo os das correções. A transcrição original do terminal não foi guardada. À data desta medição preliminar, a equipa aguardava a janela completa com os modelos finais. A medição de 15/12 e a bateria de 16/12 constam da secção 7.0. [Proveniência dos testes](../reports/t20/preliminary/README.md) e [hora de estabilização da T17](../reports/t17/final.json).

## 8. Limitações

- **Um só PC (ensaio de 08/12).** O stack, os coletores do PC e a sonda correram na mesma máquina e na mesma VM do Docker; uma falha do PC parava tudo. A execução final é na VM da equipa, separada da recolha de treino no PC.
  - O corte de energia de 07/12, das 20:15 às 20:22, aparece como 14 erros de rede no log do coletor do Compose, que retomou sozinho.
  - As lacunas da recolha no PC estão em `docs/cobertura_dados.md`.
- **Reinícios do PC não testados.** Com `restart: unless-stopped`, o stack deve voltar quando o Docker Desktop arranca, mas isso não foi provocado. Os coletores do PC (janelas do PowerShell) não reiniciam sozinhos.
- **Chave BODS no histórico do Git.** Está em 7 commits, contando com os merges dos PR. Já não está em nenhum ficheiro seguido. A rotação fica para depois da entrega (16/12).
- **Segredos no ambiente.** No Compose os segredos passam como variáveis de ambiente, visíveis com `docker inspect` a quem tem acesso ao Docker do PC. O Kubernetes (T19) usa Secrets.
- **Chave interna no PC em 08/12.** Com a chave vazia, o POST da API aceitava qualquer cliente que chegue ao porto, que só está aberto em 127.0.0.1. O cenário `auth` mostra que, com a chave definida, a API recusa os envios sem ela.
- **Quotas do BODS:**
  - dois coletores em fase até ao congelamento (secção 4);
  - no ensaio histórico no PC, o coletor de teste era o terceiro cliente com a mesma chave e os logs disponíveis não registaram HTTP 429. Na VM, a execução definitiva alternou os coletores (§7.0).
- **Logs do coletor do PC.** Não são guardados; os erros dele não entram no relatório.
- **Resolução.** API e saúde são amostradas a cada ~3 s; BODS e previsões vêm das horas exatas nas bases.
- **SQLite e Compose (ensaio de 08/12 anterior à T05).** Os resultados das secções 7.1 e 7.2 foram medidos em SQLite. A T05 adapta `validation.py` ao backend operacional e acrescenta o cenário `postgres_stop` ao `resilience.py`; os resultados de bloqueio SQLite não são resultados PostgreSQL. Ver `docs/persistencia.md` para os ensaios de migração e recuperação. A bateria automatizada PostgreSQL correu a 12/12 num stack descartável, com os 9 cenários OK (`docs/persistencia.md`, «Revisão e ensaio de resiliência»); a medição operacional de 15/12 e a bateria final de 16/12 constam da secção 7.0. A validação Kubernetes (T19) está em `docs/kubernetes.md`.
