# Contrato de dados — IACD London Bus (T02)

**Estado:** acordado pelo grupo (Ricardo, João e Francisco) em 06/12/2026.
**Implementação de referência:** `Demo/contract.py`. Se este documento e o código divergirem, corrige-se um deles no mesmo PR.

## 1. Objetivo

Fixar o significado de cada campo e as regras que todos os componentes seguem (coletor, matcher, chegadas observadas, features, modelo e API), para que os dados se possam juntar sem conversões feitas à mão em cada script.

## 2. Onde estão os dados

- Em runtime Compose (T05), as tabelas operacionais ficam em PostgreSQL, no volume `postgres-data`. Os snapshots históricos continuam em SQLite (`bus_data.db`, `IACD_DATA_DIR`, por omissão `Demo/data/`); para recolhas longas usar uma pasta fora do OneDrive, por exemplo `C:\IACD_data`. Ver `docs/persistencia.md` para o esquema e procedimento de migração.
- Tabelas atuais: `raw_payloads`, `route_stops`, `route_geometry`, `vehicle_observations` e `vehicle_matches` (T06, escrita por `matcher.py --historical`).
- Countdown e disrupções (T04, escritas por `countdown.py`): `countdown_snapshots` (uma linha por resposta guardada da TfL), `countdown_predictions` (uma linha por autocarro e paragem) e `line_disruptions` (uma linha por disrupção, com `first_seen_at` e `last_seen_at`).
- Chegadas observadas (T07, reconstruída por `arrivals.py`): `observed_arrivals`, uma linha por passagem de um autocarro por uma paragem e uma por partida da origem.
- Dataset de ETA (T11, gerado por `features.py`): `datasets/eta_<data>.csv.gz`, uma linha por relato e paragem à frente, e `datasets/history_<data>.json`, as medianas históricas. Colunas e regras em `docs/dicionario_dados.md`.
- Arquivo bruto em `raw/`: XML do BODS (`.xml` ou `.xml.gz`) e JSON da TfL. Permite reconstruir campos sem voltar a chamar as APIs (`collector.py --backfill-raw`).
- Todos os instantes estão em UTC, no formato ISO 8601.

## 3. Chaves e vocabulário

| Conceito | Campo | Valores / formato | Origem |
| :--- | :--- | :--- | :--- |
| Linha | `line_ref` | Número público: `"38"`, `"73"`, `"158"` | BODS `PublishedLineName`. Nunca usar `LineRef` nem o filtro `?lineRef=` (devolve outra linha). |
| Veículo | `vehicle_ref` | Ex.: `"LTZ1354"` | BODS `VehicleRef` |
| Sentido | `direction` | `"outbound"` / `"inbound"` (vocabulário TfL) | Traduzido no coletor: `"1"` → `outbound`, `"2"` → `inbound` |
| Sentido bruto | `direction_ref` | `"1"` / `"2"` | Só para auditoria. Não usar em joins. |
| Viagem | `vehicle_journey_ref` | Ex.: `"540682"` | BODS `VehicleJourneyRef` (presente em ~99,7% dos registos) |
| Chave da viagem | (`line_ref`, `vehicle_journey_ref`, data de `origin_aimed_departure`) | | Se `vehicle_journey_ref` for nulo: (`vehicle_ref`, `origin_aimed_departure`) |
| Paragem | `atco_code` | Código ATCO, `"490…"` | TfL Route Sequence |
| Ordem da paragem | (`direction`, `branch_index`, `sequence_order`) | Inteiros a partir de 0 | TfL Route Sequence |
| Partida programada | `origin_aimed_departure` | Instante ISO 8601 | BODS `OriginAimedDepartureTime` |
| Observação | `vehicle_observations.id` | Inteiro | É o `observation_id` da API (em texto) |

O mapeamento `"1"`/`"2"` foi verificado em 06/12/2026 nas três linhas (1 137 observações, em duas bases de dados diferentes).

## 4. Tempo e qualidade dos dados

- **Instante do evento = `recorded_at`** (quando o autocarro reportou a posição). `fetched_at` é só o momento da recolha e nunca serve como instante do evento.
- **Atraso de reporte** = `fetched_at − recorded_at`. Mediana de cerca de 50 s, mas cerca de 20% dos registos têm mais de 5 min, alguns com horas (autocarros que deixaram de reportar mas continuam no feed).
- **Tempo real:** excluir registos com atraso de reporte acima de **300 s** (`LIVE_MAX_STALENESS_S`, o mesmo valor de `VEHICLE_MAX_STALENESS_S` na API).
- **Histórico:** o BODS repete o último reporte de cada autocarro em vários ciclos. Guarda-se **uma linha por (`vehicle_ref`, `recorded_at`)**.
- **Cadência da recolha:** um ciclo a cada 25 s.

## 5. Posição na rota (T06)

Cada observação é projetada na geometria da estrada **do seu próprio sentido**. Resultado em `vehicle_matches`:

- `route_arc_m`: distância ao longo da rota desde a primeira paragem, em metros.
- `seg_from_atco` / `seg_to_atco`: paragens do segmento em que o autocarro está.
- `seg_t`: progresso no segmento, de 0 a 1.
- `dist_m`: distância à estrada.
- `off_route`: verdadeiro se `dist_m` > 100 m.

A **próxima paragem é `seg_to`**. `nearest_stop` serve apenas como referência visual.

## 6. Chegada observada: a verdade para o ETA (T07)

- A passagem por uma paragem é o instante **interpolado** entre as duas observações consecutivas da mesma viagem cujo `route_arc_m` fica antes e depois da paragem. Para um autocarro parado na paragem, esse instante fica algures dentro da espera.
- O intervalo entre essas duas observações (`gap_s`) fica guardado como medida de incerteza. Passagens com `gap_s` acima de 180 s (`ARRIVAL_MAX_GAP_S`) são descartadas.
- Antes de interpolar, cada viagem fica só com o ramo em que caiu a maioria das suas observações, e perde as observações fora da rota, as que ficam mais de 30 m atrás do ponto mais avançado já atingido e as que exigiriam mais de 80 km/h. Recuos menores (ruído do GPS) contam como autocarro parado.
- Resultado em `observed_arrivals`: `trip_key`, `vehicle_ref`, `stop_seq`, `atco_code`, `passed_at`, `gap_s` e `method` (`passage` ou `departure`).
- Verificação a 06/12/2026 (55 min de dados, 128 viagens): nenhuma passagem fora de ordem, velocidade entre paragens com mediana de 13 km/h e nenhuma acima de 80 km/h, 95% das paragens percorridas com passagem registada.
- O **Countdown (TfL Arrivals) é uma previsão, não a chegada real.** O nosso modelo e o Countdown são avaliados contra a chegada observada, no mesmo veículo, paragem e instante de corte.
- **Previsão do Countdown no instante de corte *t*:** a linha de `countdown_predictions` com o mesmo `vehicle_ref` e `atco_code` e o maior `tfl_timestamp` ≤ *t*. A TfL atualiza as previsões cerca de 30 em 30 s. O `vehicleId` da TfL é igual ao `vehicle_ref` do BODS e o `naptanId` é o código ATCO. O `tripId` da TfL coincide com o `vehicle_journey_ref` só em parte dos casos (27 em 41 autocarros a 06/12/2026), por isso não serve para fazer a junção.

## 7. Definições de atraso

O BODS só dá o horário de partida da primeira paragem (`origin_aimed_departure`). Não há horário por paragem, por isso só a primeira definição é um atraso face ao horário. As outras comparam com o habitual e devem ser apresentadas assim (regra 3 do plano).

1. **Atraso à partida** (face ao horário) = partida observada da paragem de origem − `origin_aimed_departure`. A partida observada é o instante em que o autocarro passa 30 m além da paragem de origem (`DEPARTURE_OFFSET_M`). Nas linhas de alta frequência a TfL gere os intervalos entre autocarros e não o horário, por isso há partidas adiantadas e atrasadas: a 06/12/2026, em 26 partidas, mediana de 6 s, 10% mais de 147 s adiantadas e 10% mais de 212 s atrasadas.
2. **Atraso no segmento** (face ao habitual) = tempo observado a percorrer o segmento entre duas paragens − mediana histórica desse segmento, na mesma hora (blocos de 1 h) e no mesmo tipo de dia (útil / fim de semana). Na API: `segment_delay_s`.
3. **Rácio de headway** = intervalo observado desde o autocarro anterior da mesma linha e sentido, na mesma paragem ÷ mediana histórica desse intervalo. Acima de 1,5 indica irregularidade (`ALERT_HEADWAY_RATIO` na API). Na API: `headway_ratio`.
4. **Velocidade média** = distância percorrida ao longo da rota ÷ tempo, nos últimos 5 minutos da viagem. Na API: `avg_speed_kmh`.
5. **Evento de atraso** (rótulo do modelo de risco, T13) = a soma do atraso no segmento (definição 2) dos segmentos percorridos nos 15 minutos seguintes ao instante de corte é superior a 120 s. No código: `DELAY_EVENT_THRESHOLD_S` e `DELAY_EVENT_HORIZON_MIN`.
   - Implementado no T13 (`features.risk_label`): atraso = tempo decorrido na janela − mediana do tempo para percorrer o mesmo troço, com segmentos parciais nas pontas. Quando a janela começa e acaba em paragens, é a soma acima; um autocarro parado sem passar nenhuma paragem também conta. A janela acaba no fim da rota se este chegar antes, e as janelas sem relatos suficientes são descartadas. Pormenores em `docs/modelos.md` §2.2.

## 8. Corte temporal (sem fuga de dados)

- Uma previsão feita no instante *t* só usa observações com `recorded_at` ≤ *t*, e medianas históricas calculadas apenas com dados anteriores ao período de teste.
- A divisão entre treino e teste é cronológica (por exemplo, os primeiros dias para treino e o último para teste), nunca aleatória.
- Horizonte do risco de atraso: 15 a 30 minutos (`horizon_min`).
- Implementado no T11 (`features.py`): uma passagem só é conhecida no `recorded_at` do relato seguinte; treino = passagem-alvo antes do instante de divisão *S*, teste = corte em *S* ou depois, e as amostras que atravessam *S* são descartadas. Pormenores em `docs/dicionario_dados.md` §3.

## 9. Ligação à API (`PredictionIn` em `Api_service/app/schemas.py`)

| Campo da API | Valor |
| :--- | :--- |
| `observation_id` | `str(vehicle_observations.id)` da observação usada na previsão |
| `vehicle_id` | `vehicle_ref` |
| `line` | `line_ref` |
| `direction` | `direction` (`"outbound"` / `"inbound"`) |
| `stop_id` | `atco_code` da paragem prevista |
| `recorded_at` | `recorded_at` da observação, com fuso (obrigatório) |
| `fetched_at` | `fetched_at` da observação (opcional). Serve para medir a latência da recolha até à previsão (T20) |
| `eta_seconds` | Segundos desde o `recorded_at` da observação até à chegada prevista |
| `delay_risk` | Probabilidade (0 a 1) de atraso acima do limiar no horizonte |
| `horizon_min` | 15 ou 30 |
| `model_version` | Ex.: `"eta-baseline-2026-12-07"` |
| `features` | `avg_speed_kmh`, `segment_delay_s`, `headway_ratio`, conforme a secção 7 |

A API acrescenta `predicted_at` (quando recebeu a previsão), `expected_arrival` = `recorded_at` + `eta_seconds` e `freshness_s`. O worker (T17) publica cada ciclo de uma vez em `POST /predictions/batch`.

Alertas (T16): o risco é do autocarro, por isso há no máximo um alerta aberto por `vehicle_id`. É atualizado a cada previsão nova acima do limiar, fecha quando o risco desce abaixo do limiar menos uma margem, e expira se o autocarro deixar de ser previsto. Pormenores em `docs/servico_inferencia.md` §7.

## 10. Pontos acordados (06/12/2026)

- [x] **João:** `eta_seconds` contado a partir do `recorded_at` da observação. Para isso, o `PredictionIn` passa a guardar `recorded_at`; `predicted_at` é só o momento em que a API recebe o pedido. Implementado na T14 (06/12/2026).
- [x] **João:** `stop_id` em código ATCO e `direction` no vocabulário TfL (os dados fictícios já usam `inbound`/`outbound`).
- [x] **Grupo:** limites de 300 s (tempo real, `LIVE_MAX_STALENESS_S`) e 180 s (interpolação das chegadas, `ARRIVAL_MAX_GAP_S`).
- [x] **Grupo:** evento "atraso" para o modelo de risco (T13): atraso acumulado nos segmentos acima de 120 s nos próximos 15 minutos (secção 7, definição 5).

T05 (Francisco): o esquema PostgreSQL mantém os nomes e os formatos das colunas deste contrato. A migração é por cópia; não se altera o histórico SQLite do treino.
