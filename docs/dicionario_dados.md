# Dicionário de dados: dataset de ETA (T11)

Gerado por `Demo/features.py` a partir de `bus_data.db`. Regras de base em `docs/data_contract.md` (§6 chegada observada, §7 definições de atraso, §8 corte temporal). O modelo de ETA treinado com este dataset (T12) está descrito em `docs/modelos.md`.

## 1. Como gerar

```powershell
python Demo/features.py --db C:\IACD_data\bus_data.db                          # 30% final do tempo para teste
python Demo/features.py --db C:\IACD_data\bus_data.db --split-at 2026-12-13T00:00:00Z
python Demo/features.py --db C:\IACD_data\bus_data.db --test-frac 0           # tudo treino (histórico para o worker, T17)
python Demo/features.py --db C:\IACD_data\bus_data.db --no-export             # só as verificações
```

- Corre primeiro o `matcher.py --historical` para os relatos novos (como o `arrivals.py`), exceto com `--no-match`.
- Escreve em `IACD_DATA_DIR/datasets/` (fora do Git):
  - `eta_<data>.csv.gz`: uma linha por amostra, com as colunas da §4.
  - `risk_<data>.csv.gz`: o dataset do modelo de risco (T13), uma linha por relato, com as colunas da §8.
  - `history_<data>.json`: as medianas históricas (§5), o instante de divisão, o horizonte, as versões (`features_version`, `risk_version`, `matcher_version`, `arrivals_version`) e as contagens.
- Imprime as verificações: amostras por divisão e por linha, percentagem de valores em falta, percentis do alvo e MAE de referência no teste; para o risco, amostras descartadas e taxa do evento por divisão e linha.

## 2. Amostra e alvo

- **Amostra** = (um relato GPS de uma viagem, no instante de corte *t* = `recorded_at`; uma paragem *k* mais à frente na mesma viagem).
  - Só entram relatos da trajetória limpa da viagem (`arrivals.clean_track`: sem relatos fora da rota, a recuar ou impossíveis) e que estejam entre duas paragens do ramo.
  - Só entram paragens com **passagem observada** (`observed_arrivals`, `method = passage`) até `--horizon-min` minutos depois de *t* (30 por omissão).
- **Alvo** `eta_s` = `passed_at` − *t*, em segundos.
- Cada relato dá várias amostras, uma por paragem dentro do horizonte (cerca de 10 por relato nas linhas 38, 73 e 158).

## 3. Informação disponível em *t* e divisão treino/teste

- As features usam só:
  - a trajetória do próprio autocarro até *t*;
  - passagens e segmentos já **conhecidos** em *t*. Uma passagem é interpolada entre dois relatos, por isso só é conhecida no `recorded_at` do relato seguinte, e não no instante da passagem;
  - medianas históricas calculadas só com o período de treino e, numa amostra de treino, sem o seu dia de serviço (§5).
- O `build_dataset` verifica isto em cada relato: a informação mais recente usada não pode ser posterior a *t*. A passagem-alvo nunca é conhecida em *t*.
- **Divisão cronológica** no instante *S*, por omissão o quantil 70% dos instantes dos relatos (`--test-frac 0.3`), ou `--split-at`:
  - treino: amostras com `passed_at` < *S*;
  - teste: amostras com *t* ≥ *S*;
  - as amostras que atravessam *S* (*t* < *S* ≤ `passed_at`) são descartadas, para nenhum alvo do treino cair no período de teste.
- As medianas (§5) usam só segmentos e intervalos conhecidos antes de *S*. As amostras de treino usam, além disso, as medianas sem o seu próprio dia de serviço (§5, t11.2).

## 4. Colunas

Os valores em falta são `NaN` (vazio no CSV). Os modelos baseados em árvores (LightGBM, `HistGradientBoosting`) tratam-nos sem imputação.

### Identificação e auditoria (não são features)

| Coluna | Tipo | Definição |
| :--- | :--- | :--- |
| `observation_id` | inteiro | `vehicle_matches.observation_id` do relato no instante de corte |
| `trip_key` | texto | chave da viagem do `arrivals.py` (`linha\|vehicle_journey_ref\|data`) |
| `vehicle_ref` | texto | veículo (igual no BODS e na TfL) |
| `branch_index` | inteiro | ramo da rota (TfL) em que a viagem foi associada |
| `stop_seq` | inteiro | posição da paragem-alvo no ramo (0 = origem) |
| `atco_code` | texto | código ATCO da paragem-alvo |
| `t` | instante UTC | instante de corte: `recorded_at` do relato |
| `passed_at` | instante UTC | passagem observada na paragem-alvo |
| `split` | `train` / `test` | divisão cronológica (§3) |

### Alvo

| Coluna | Unidade | Definição |
| :--- | :--- | :--- |
| `eta_s` | s | `passed_at` − *t* (alvo do T12) |
| `target_gap_s` | s | `gap_s` da passagem-alvo: intervalo entre os dois relatos usados na interpolação (incerteza do alvo, sempre ≤ 180 s) |

### Features

| Coluna | Unidade | Definição | Em falta quando |
| :--- | :--- | :--- | :--- |
| `line_ref` | categoria | linha (38, 73, 158) | — |
| `direction` | categoria | `outbound` / `inbound` do ramo | — |
| `stops_ahead` | paragens | *k* − próxima paragem + 1 (1 = próxima paragem) | — |
| `dist_to_stop_m` | m | posição da paragem-alvo − `route_arc_m` do relato | — |
| `progress` | 0–1 | `route_arc_m` ÷ comprimento do ramo | — |
| `hour` | 0–23 | hora local (Europe/London) de *t* | — |
| `day_type` | 0 / 1 | 0 = dia útil, 1 = fim de semana (hora local) | — |
| `avg_speed_kmh` | km/h | velocidade média do próprio autocarro nos últimos 5 min (definição 4 do contrato) | menos de 60 s de trajetória |
| `segment_delay_s` | s | Σ(tempo observado − mediana) dos segmentos que o próprio autocarro acabou de percorrer nos últimos 10 min (definição 2) | nenhum segmento completo nesse período |
| `headway_s` | s | na última paragem por onde o autocarro passou: a sua passagem − a passagem anterior de outro autocarro da mesma linha e sentido (conhecida em *t*, até 60 min antes) | sem autocarro anterior conhecido |
| `headway_ratio` | — | `headway_s` ÷ mediana histórica do intervalo nessa paragem (definição 3; > 1,5 = irregular) | idem, ou sem mediana |
| `departure_delay_s` | s | partida observada da origem − `origin_aimed_departure` (definição 1) | partida não observada (o autocarro já ia a meio quando a recolha começou, ou a origem não foi vista) |
| `hist_travel_s` | s | Σ medianas dos segmentos entre a posição atual e *k*; o segmento atual conta só a parte que falta. É também o modelo de referência do T12 | — |
| `ahead_delay_s` | s | Σ, nos mesmos segmentos e com o mesmo peso, do atraso (observado − mediana) do último outro autocarro que os percorreu, conhecido em *t* e terminado há ≤ 30 min; 0 nos segmentos sem observação | — |
| `ahead_coverage` | 0–1 | fração desses segmentos com observação de outro autocarro | — |

### Referência do Countdown (não são features; para o T18)

| Coluna | Unidade | Definição |
| :--- | :--- | :--- |
| `countdown_eta_s` | s | `expected_arrival` − *t*, da linha de `countdown_predictions` com o mesmo `vehicle_ref` e `atco_code` e o maior `tfl_timestamp` ≤ *t* (contrato §6) |
| `countdown_age_s` | s | *t* − `tfl_timestamp` dessa linha. Não há limite de idade no ficheiro: o backtest escolhe o seu (por exemplo, 300 s, o limite de frescura da API) |

## 5. Medianas históricas (`History`)

- **Tempo de segmento**, por (linha, sentido, paragem de origem, paragem de destino): mediana dos tempos observados entre passagens consecutivas da mesma viagem.
- **Intervalo entre autocarros**, por (linha, sentido, paragem): mediana dos intervalos até 60 min entre passagens consecutivas de autocarros diferentes.
- **Escolha da mediana**, pela primeira regra com dados:
  1. mesmo tipo de dia e mesma hora, com pelo menos 3 valores;
  2. mesma hora, com pelo menos 3 valores;
  3. todos os valores desse segmento ou paragem;
  4. segmento: comprimento ÷ velocidade mediana da linha e sentido (13 km/h antes de haver dados); intervalo: mediana da linha e sentido.
- O `history_<data>.json` guarda as medianas por célula, com o número de valores. O worker (T17) carrega-o com `History.from_json` e chama `report_features` e `target_features`, as mesmas funções que geram o dataset.
- **Medianas de cada amostra (t11.2):**
  - **Dia de serviço:** das 04:00 às 04:00 de Londres (`SERVICE_DAY_START_H`). As linhas 38 e 73 não circulam entre cerca de 01:45 e 04:45, e a 158 tem pouco serviço de madrugada, por isso poucas viagens atravessam a fronteira.
  - **Amostras de teste:** usam as medianas de todo o período de treino, as do `history_<data>.json`. O worker também.
  - **Amostras de treino** (*t* < *S*): usam as medianas do período de treino **sem o seu dia de serviço**. Assim, a própria viagem e os autocarros à volta dela não entram nas suas medianas, como acontece com um relato em tempo real. Isto vale para `hist_travel_s`, os atrasos dos segmentos (`segment_delay_s`, `ahead_delay_s`, medidos face às medianas sem o dia do segmento), `headway_ratio`, as features da janela de risco e o rótulo de risco.
  - O `history_<data>.json` regista `medians` (`leave-one-day-out`), `service_day_start_h` e `train_service_days` (relatos de treino por dia de serviço). O BODS devolve alguns relatos antigos, por isso pode aparecer um dia com poucos relatos antes do início da recolha. O `features.py` avisa quando há menos de 3 dias com pelo menos 1 000 relatos (`MIN_DAY_REPORTS`, cerca de 20 min das três linhas): as medianas de cada dia vêm então de muito poucos dias.
  - `--in-sample-medians` repõe o comportamento da t11.1 (medianas com o próprio dia). Serve só para comparar as duas versões nos mesmos dados.

## 6. Limitações conhecidas

- **Medianas das amostras de treino (corrigido na t11.2).** Até à t11.2, as medianas das amostras de treino incluíam a própria viagem e as viagens à volta dela, por isso `hist_travel_s` parecia melhor no treino do que é, e os atrasos dos outros autocarros pareciam menores. Agora cada amostra de treino deixa o seu dia de serviço de fora (§5). O que fica:
  - **Fim de semana:** um sábado ou domingo de treino só tem os outros dias de fim de semana para as células (tipo de dia, hora), e passa mais vezes às regras 2 e 3;
  - **Fronteira das 04:00:** uma viagem que atravessa as 04:00 pode pôr os seus segmentos depois dessa hora nas medianas do dia anterior, através da regra 3. É raro.
- **Início da recolha.** Nas primeiras horas há poucas medianas e muitas caem nas regras 3 e 4.
- **Tipo de dia.** Até haver uma semana completa (a partir de 13/12/2026), o tipo de dia confunde-se com a hora: cada hora só foi vista num tipo de dia.
- **Paragens sem passagem.** Paragens cuja passagem foi descartada (intervalo entre relatos > 180 s) não são alvo, por isso as viagens bem observadas pesam mais.
- **Ramos.** O intervalo entre autocarros junta todos os ramos da mesma linha e sentido que passam pela paragem.

## 7. Primeira execução (06/12/2026, 20:18 UTC)

Cerca de 2,7 h de dados (domingo à tarde e noite), por isso estes valores servem apenas para validar o código:

- 255 viagens, 5 877 relatos, 66 910 amostras (treino 49 645, teste 17 265); 6 795 descartadas na divisão; nenhuma falha na verificação de fuga de dados.
- 2,4 s e 166 MB de memória. Uma semana (cerca de 430 000 relatos e 5 milhões de amostras) fica em poucos minutos e alguns GB.
- MAE no teste: `hist_travel_s` 95 s. Nas 16 649 amostras com previsão do Countdown (idade mediana 26 s): Countdown 114 s, `hist_travel_s` 90 s.
- O Countdown quase não tem viés até 2 min (−2 s em média), o que confirma que a chegada observada e a do Countdown se referem ao mesmo ponto. Depois fica cada vez mais otimista: em média −187 s entre 20 e 30 min, sobretudo na linha 73.
- Verificação manual: amostra da viagem `73|391614|2026-12-06` às 19:39:56, a 5 paragens de *University Coll Hosp / Warren St Stn*. `stops_ahead`, `dist_to_stop_m` (1 066 m) e `passed_at` (19:48:40) coincidem com o `arrivals.py --show-trip`.

## 8. Dataset de risco de atraso (`risk_<data>.csv.gz`, T13)

Uma linha por relato GPS entre duas paragens, com o rótulo do evento de atraso. O rótulo, a janela e as amostras descartadas estão descritos em `docs/modelos.md` §2.2. A divisão treino/teste usa o mesmo instante *S* do dataset de ETA, e as medianas são as mesmas: as do `history_<data>.json` no teste e, no treino, as sem o dia de serviço da amostra (§5).

### Identificação e janela (não são features)

| Coluna | Tipo | Definição |
| :--- | :--- | :--- |
| `observation_id`, `trip_key`, `vehicle_ref`, `branch_index`, `t` | — | como na §4 |
| `window_end` | instante UTC | fim da janela: *t* + 15 min, ou o fim da rota se chegar antes |
| `split` | `train` / `test` | treino = `window_end` < *S*; teste = *t* ≥ *S* |
| `window_s` | s | `window_end` − *t* (900, ou menos quando a janela acaba no fim da rota) |

### Rótulo

| Coluna | Unidade | Definição |
| :--- | :--- | :--- |
| `future_delay_s` | s | tempo decorrido na janela − mediana histórica do tempo para percorrer o mesmo troço |
| `delay_onset_s` | s | segundos depois de *t* em que esse atraso, medido desde *t*, passa pela primeira vez de 120 s (interpolado entre relatos da janela). Em falta se nunca passar. Existe sempre quando `delay_event` = 1. Só o backtest (T18) o usa, para a antecedência dos alertas; nunca é feature |
| `delay_event` | 0 / 1 | 1 se `future_delay_s` > 120 s (contrato §7, definição 5). Alvo do T13 |

### Features

| Coluna | Unidade | Definição |
| :--- | :--- | :--- |
| `line_ref`, `direction`, `progress`, `hour`, `day_type`, `avg_speed_kmh`, `segment_delay_s`, `headway_s`, `headway_ratio`, `departure_delay_s` | — | como na §4 |
| `window_median_s` | s | mínimo entre 900 s e a mediana do tempo até ao fim da rota |
| `window_stops` | paragens | paragens à frente cuja mediana acumulada fica dentro de 900 s |
| `ahead_delay_window_s` | s | `ahead_delay_s` (§4) até à última dessas paragens; 0 se não houver nenhuma |
| `ahead_coverage_window` | 0–1 | `ahead_coverage` (§4) até à última dessas paragens; em falta se não houver nenhuma |
