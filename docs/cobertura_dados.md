# Cobertura dos dados e snapshot (T09)

Código: `Demo/coverage.py`. Testes: `Demo/tests/test_coverage.py`.

Critério da T09: *acumular 24–48 h no mínimo (de preferência vários dias); verificar a cobertura das linhas 38, 73 e 158, as lacunas, os timestamps, o volume e as previsões Countdown emparelháveis; guardar snapshot e relatório.*

O script faz as duas partes:
- um **relatório** sobre a base de dados que pode correr-se a qualquer momento;
- no congelamento, um **snapshot**: uma cópia fixa da base, com o seu SHA-256, de onde saem o treino final, o backtest e o relatório final.

A execução final é sobre os dados congelados (fim de 13/12/2026); resultados na §4.

## 1. Como correr

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/coverage.py                                       # base em uso, só leitura
python Demo/coverage.py --snapshot C:\IACD_data\snapshots     # congelamento (secção 3)
python Demo/coverage.py --db C:\IACD_data\snapshots\bus_data_<carimbo>.db --out-dir reports   # relatório final
```

- **Só leitura.** Sem `--snapshot`, a base (`--db`, por omissão a do `contract.py`) é aberta só para leitura. Pode correr com os coletores a escrever: em 07/12 demorou 40 s com 380 MB.
- **Matching.** As secções 5 e 6 usam o matching que já está na base (da versão atual do `matcher.py`). Os relatos depois do último matching aparecem num aviso; para os incluir, corre-se antes o `features.py` ou o `matcher.py --historical`, ou usa-se `--snapshot`.
- **Opções:**
  - `--line`: só algumas linhas;
  - `--gap-s` (120 s): lacuna entre dois pedidos BODS;
  - `--countdown-gap-s` (300 s): lacuna entre duas respostas Countdown novas;
  - `--silence-min` (30 min): silêncio de uma linha.
- **Saída:** `coverage_<carimbo>.md` (em português) e `coverage_<carimbo>.json` em `IACD_DATA_DIR/reports/`, ou em `--out-dir`. `--no-save` só imprime.
- **Avisos** no relatório:
  - menos de 48 h de recolha;
  - falhas do BODS com mais de 10 min;
  - o `countdown.py` parado mais de 600 s;
  - uma linha sem relatos num dia;
  - relatos ainda sem matching;
  - menos de 50% das passagens com previsão Countdown;
  - relatos com `recorded_at` no futuro.

## 2. O que verifica

Dias e horas de Londres (iguais a UTC em dezembro). Um **relato** é um par (`vehicle_ref`, `recorded_at`) distinto: o BODS repete o último relato de cada autocarro em vários pedidos. Um relato **recente** tem até 300 s quando chega (`LIVE_MAX_STALENESS_S`).

### 2.1 Volume

- **Por dia e linha:**
  - linhas de `vehicle_observations`;
  - relatos, no dia da primeira receção;
  - autocarros;
  - viagens (`vehicle_journey_ref` + dia, a chave do `arrivals.py`);
  - horas com algum relato recente;
  - previsões Countdown.
- **Pedidos BODS por dia:** horas cobertas = soma dos intervalos entre pedidos até 120 s. Um dia é **completo** com 23 h ou mais.
- **Perfil do serviço:** média de autocarros com relato recente por pedido, por hora e tipo de dia (útil ou fim de semana).

### 2.2 Lacunas

- **BODS.** `raw_payloads` tem uma linha por pedido, mesmo com `--raw none`.
  - Dá o intervalo entre pedidos (mediana, p95, máximo) e a lista das lacunas com mais de 120 s.
  - *Tempo sem dados* = soma de cada lacuna menos um ciclo de 25 s.
- **Countdown.** O `countdown.py` pede de 30 em 30 s, mas só guarda a resposta quando o `timestamp` da TfL avança. Uma lacuna Countdown pode, por isso, ser cache da TfL.
  - Os **pedidos de disrupções** (um por linha a cada 300 s, guardados mesmo sem disrupções) mostram se o processo estava a correr.
  - Mais de 600 s sem eles = processo parado.
- **Silêncios por linha:** 30 min ou mais sem relatos recentes da linha. Quase sempre é a noite sem serviço.

### 2.3 Timestamps

- **Primeira receção:** primeiro `fetched_at` − `recorded_at` de cada relato (mediana, p90, p99, máximo), e a parte com até 300 s (*servíveis*, o limite do worker).
  - Ficam de fora os relatos gravados antes do primeiro pedido.
  - Depois de uma lacuna, os relatos dessa lacuna chegam com atraso.
- **Repetições:** em quantas respostas aparece cada relato (1, 2, 3, 4–10, mais de 10).
- **Intervalo entre relatos** distintos seguidos do mesmo autocarro e linha, até 30 min (mais é pausa no serviço). Acima de 180 s (`ARRIVAL_MAX_GAP_S`) uma passagem não é interpolada (T07).
- **Relógios:**
  - relatos com `recorded_at` depois do pedido que os trouxe;
  - linhas com `recorded_at` anterior a um relato do mesmo autocarro já recebido (o feed a andar para trás);
  - atraso das respostas Countdown face ao `timestamp` da TfL;
  - previsões com `timeToStation` negativo.
- **Campos vazios** por linha: `recorded_at`, veículo, posição, direção, viagem e partida prevista.

### 2.4 Matching e passagens

- **Matching** da versão atual, sobre os relatos gravados até ao último com matching:
  - parte com matching;
  - fora do percurso (> 100 m);
  - regra da direção (`DirectionRef` do BODS, rumo do autocarro, todas).
- **Trajetórias e passagens.** São reconstruídas em memória com `arrivals.load_trips` e `trip_events` (nada é escrito):
  - viagens, e viagens com pelo menos uma passagem;
  - relatos excluídos por motivo (fora do percurso, para trás, rápidos demais, noutro ramo, sem viagem);
  - passagens e partidas;
  - passagens não interpoladas (intervalo > 180 s);
  - **cobertura das paragens** = passagens ÷ paragens entre o primeiro e o último relato de cada viagem;
  - passagens por viagem (só as viagens com passagens);
  - intervalo entre os dois relatos de cada passagem.

### 2.5 Previsões Countdown emparelháveis

- **Emparelhamento.** Para cada passagem observada desde o início da recolha Countdown, procura-se a previsão mais recente para o mesmo veículo e paragem feita até à passagem. É o `features.add_countdown`, com t = a hora da passagem (contrato §6).
  - *Com previsão ≤ 300 s*: feita até 300 s antes da passagem, como no backtest.
  - *Nos 30 min antes*: alguma previsão nos 30 min antes.
  - *Idade mediana* da previsão emparelhada.
  - *Erro mediano*: |chegada prevista − passagem| dessa previsão. É só uma verificação de que o emparelhamento está certo; a comparação com o modelo é a do backtest (T18).
- **As chaves juntam-se?**
  - Autocarros (linha, dia) do Countdown vistos no BODS, e o contrário.
  - Paragens do Countdown (`naptanId`) que estão no percurso (`route_stops`), e o contrário.

### 2.6 Disrupções

As linhas de `line_disruptions`: linha, categoria, criação, quando foi vista pela primeira e pela última vez, paragens afetadas e descrição.

## 3. Snapshot e congelamento (13–14/12/2026)

`--snapshot DIR` faz, por esta ordem:

1. Copia `--db` para `DIR/bus_data_<carimbo>.db` com a API de backup do SQLite. A cópia é consistente mesmo com os coletores a escrever. Recusa se o ficheiro já existir.
2. Só na cópia:
   - corre o `matcher.run_historical` nos relatos ainda sem matching;
   - refaz a `observed_arrivals`, para a cópia ficar coerente.
3. Fecha a cópia, calcula o SHA-256 e escreve-o em `bus_data_<carimbo>.db.sha256` (formato do `sha256sum`). Se algum passo falhar, a cópia é apagada.
4. Faz o relatório sobre a cópia, só para leitura.

A base de origem não é alterada.

Daí em diante, a cópia **só se lê**: qualquer escrita muda o hash. Por exemplo `features.py` sem `--no-match`, `matcher.py --historical` ou `arrivals.py`. Em 07/12 confirmou-se que `features.py --no-match` e o próprio relatório deixam o hash igual.

**Procedimento:**

1. **Fim de domingo 13/12** (meia-noite de Londres = 14/12 00:00 UTC):
   - parar os dois coletores do anfitrião (Ctrl+C nas janelas do PowerShell). Já não são precisos, e assim a cópia não compete com as escritas: com cerca de 2,4 GB demora uns 20 s, e o coletor espera no máximo 30 s pelo SQLite;
   - o Compose continua a correr: tem a sua própria base.
2. **Snapshot:** `python Demo/coverage.py --snapshot C:\IACD_data\snapshots`. Confirmar o hash com `Get-FileHash <snapshot> -Algorithm SHA256`.
3. **Treino (14/12), sempre com `--db <snapshot> --no-match`:**
   - `features.py --split-at <corte>` para os modelos de avaliação;
   - `features.py --test-frac 0` para o histórico de produção;
   - depois `eta_model.py` e `risk_model.py` sobre os datasets.
4. **Backtest e drift:** `backtest.py --db <snapshot> --out-dir reports` e `drift.py --out-dir reports`, com os modelos de avaliação (`relatorio_ml.md` §9).
5. **Relatório final:** `coverage.py --db <snapshot> --out-dir reports` (§4). Fica no repositório; o snapshot não (tamanho). O hash está no relatório do congelamento (`reports/coverage_20261214T002631Z.md` §8).
6. **Guardar** o snapshot e o `.sha256` em `C:\IACD_data\snapshots\` até depois da entrega.

**Feito (14/12/2026):** coletores parados às 00:14 UTC; o watchdog foi desativado e um ficheiro `STOP` impede-o de arrancar outro coletor. Snapshot `C:\IACD_data\snapshots\bus_data_20261214T001755Z.db` (1 908 MB), SHA-256 `3d95e2d710551f779f6537ba8c083a4893b0748fef2c49cecb53e51e77c1b929`, igual ao `Get-FileHash`. O relatório dessa execução fica em `reports/coverage_20261214T002631Z.md` (com o hash, §8); o relatório final sobre o snapshot em `reports/coverage_20261214T220441Z.md` (§4). Backtest e drift: `docs/relatorio_ml.md` §9.

## 4. Resultados finais (snapshot de 14/12/2026)

`python Demo/coverage.py --db C:\IACD_data\snapshots\bus_data_20261214T001755Z.db --out-dir reports` (4 min): `reports/coverage_20261214T220441Z.md`.

| Ponto | Resultado |
| :--- | :--- |
| Duração | 174,6 h, de 06/12 17:38 a 14/12 00:14 UTC; dias completos (≥ 23 h de pedidos BODS): 07/12, 08/12, 12/12 e 13/12 |
| Linhas em todos os dias | 38, 73 e 158: sim |
| Volume | 1 277 631 linhas BODS, 342 156 relatos distintos (3,7 repetições em média), 10 102 viagens, 5 901 587 previsões Countdown |
| Lacunas BODS | 14 com mais de 120 s, cerca de 33,4 h sem dados (tabela abaixo) |
| Timestamps | 1.ª receção 28 s depois do GPS (mediana), p99 47 s; 99,97% servíveis (≤ 300 s); nenhum no futuro nem para trás |
| Intervalo entre relatos do mesmo autocarro | 49 s em mediana, p90 74 s; 2,6% acima de 180 s (ASM-01 supunha ~30 s) |
| Matching | 100% dos relatos; fora do percurso 5,8% (38: 7,9%, 73: 8,5%, 158: 0,8%) |
| Passagens | 157 991; 93,8% das paragens percorridas |
| Countdown emparelhável | 96,3% das passagens com previsão ≤ 300 s antes; 97,2% nos 30 min antes |
| Disrupções | 4: desvios da 38 em St John Street (07–09/12) e Farringdon Road (13/12); da 73 em Albion Road (07–08/12) e Tottenham Court Road (10/12) |

**Lacunas e causas.** Cada causa vem do registo de eventos do Windows do PC da recolha.

| Início (UTC) | Duração | Causa |
| :--- | ---: | :--- |
| 07/12 20:15 | 5,9 min | Corte de energia |
| 09/12 04:58 | 8,0 h | Reinício do Windows Update (planeado pelo sistema) |
| 09/12 21:47 | 6,0 h | Suspensão (Modern Standby, `Kernel-Power` 105 → 506) depois de o carregador falhar; Wi-Fi desligado |
| 10/12 04:35 | 6,8 h | Ecrã azul 0x116 (VIDEO_TDR_FAILURE, controlador NVIDIA) |
| 10/12 18:01 | 4,6 min | Ecrã azul 0x3B |
| 10/12 19:26 | 10,2 min | Suspensão, carregador |
| 10/12 19:39 | 23,4 min | Suspensão, carregador |
| 10/12 22:09 | 4,1 min | Suspensão, carregador |
| 10/12 22:23 | 5,1 h | Suspensão, carregador |
| 11/12 08:07 | 6,5 h | Ecrã azul 0x116; o PC reiniciou, mas os coletores só voltaram no início de sessão |
| 12/12 02:03 | 3,4 min | Ecrã azul 0x3B |
| 12/12 21:29 | 4,6 min | O carregador falhou (`Kernel-Power` 105) e o Wi-Fi caiu e voltou 5 min depois |
| 13/12 16:24 | 4,6 min | Idem |
| 13/12 23:42 | 2,0 min | Desconhecida: nenhum evento de energia ou de rede |

As lacunas Countdown coincidem com estas. A partir de 12/12 ~12:50 UTC a suspensão ficou desligada e um watchdog (tarefa agendada fora do repositório) reiniciava os coletores. Daí em diante as falhas duraram no máximo 5 min.

**Efeito nos dados:** faltam as manhãs de quarta 09/12 e quinta 10/12 e a tarde de sexta 11/12 até às 14:36. O corte da avaliação ficou por isso a 11/12 03:00 UTC, dentro de uma falha noturna. Assim o teste tem a única manhã de dia útil tardia que restava (sexta) e o fim de semana completo; em troca, o treino de avaliação não tem fim de semana de dia (`relatorio_ml.md` §2.5, §7.2).

## 5. Resultados do ensaio (07/12/2026, não finais)

Ensaio de `--snapshot` sobre a base do anfitrião: 29,6 h de recolha, de 06/12 17:38 a 07/12 23:14. Correu em 69 s: 3 s a cópia, o matching de 22 123 relatos na cópia e o relatório.

- **Volume:**
  - 254 286 linhas BODS e 72 450 relatos distintos (3,5 repetições cada);
  - 2 169 viagens;
  - 1,24 milhões de previsões Countdown.
  - A base cresce cerca de 320 MB por dia: perto de 2,4 GB no congelamento.
- **Lacunas:**
  - pedidos BODS de 25 em 25 s, com uma lacuna de 5,9 min a 07/12 às 20:15;
  - à mesma hora, o Countdown parou 7,6 min e os pedidos de disrupções 10 min: foram os dois processos do anfitrião ao mesmo tempo, não os feeds;
  - silêncios noturnos da linha 38 (01:40–04:49) e da 73 (01:56–04:47); a 158 tem autocarros a noite toda.
- **Timestamps:**
  - primeira receção 27 s depois do GPS em mediana (p99 51 s, máximo 3,6 min): 100% dos relatos servíveis;
  - nenhum relato no futuro e nenhum feed a andar para trás;
  - intervalo entre relatos de 49 s em mediana (p90 77 s); 2,6% acima de 180 s.
  - Respostas Countdown 9 s depois do `timestamp` da TfL.
  - Sem viagem: 2,8% das linhas da 38 e 3,3% da 73.
- **Matching:**
  - 100% dos relatos têm matching;
  - fora do percurso 6,2%: linha 38 10,6%, linha 73 8,2%, linha 158 0,7%. Coincide com os desvios das disrupções vistas: a 38 em St John Street desde 06/12 10:50, a 73 em Albion Road desde 07/12 12:27.
- **Passagens:**
  - 2 186 viagens, das quais 1 390 com passagens. As outras são autocarros parados num terminal: cerca de 90% têm menos de 200 m de trajetória, a maior parte no fim do percurso;
  - 34 028 passagens, cobertura das paragens 93,4%;
  - 2 390 passagens não interpoladas (intervalo > 180 s).
- **Countdown:**
  - 96,6% das passagens têm previsão feita até 300 s antes (linha 73: 92,8%; 158: 99,5%) e 97,6% nos 30 min antes;
  - idade mediana 39 s, erro mediano da última previsão 16 s;
  - todos os autocarros e paragens do Countdown estão no BODS e no percurso;
  - 88–95% dos autocarros do BODS aparecem no Countdown.

**Leitura.** Com um dia completo, o critério mínimo (24–48 h) já está cumprido. A semana até 13/12 cobre cada hora em dias úteis e fim de semana. Os dados chegam a tempo, as chaves do Countdown juntam-se às do BODS e quase todas as passagens têm uma previsão Countdown para comparar.

## 6. Limitações

- **Base de dados.** Só a base do treino (recolha no anfitrião); a do Compose é outra.
- **Pedidos falhados.** Não deixam registo: as lacunas medem-se entre pedidos guardados.
- **Viagens.** Contadas por `vehicle_journey_ref` + dia; os relatos sem viagem não contam.
- **Topologia.** O matching usa só a topologia TfL mais recente. Os desvios aparecem como relatos fora do percurso, não como outro percurso.
- **Hash.** Descreve o ficheiro inteiro, incluindo o matching e a `observed_arrivals` feitos na cópia. Correr outra versão do matcher sobre o snapshot muda-o.
