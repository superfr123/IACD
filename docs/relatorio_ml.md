# Relatório de ML e dados (T22)

> **Estado a 14/12/2026: números finais.** Vêm do snapshot congelado a 14/12 00:17 UTC (SHA-256 `3d95e2d7…`), dos modelos de avaliação `eta_20261214T122452Z` e `risk_20261214T122503Z` (corte a 11/12 03:00 UTC) e dos relatórios `backtest_20261214T220555Z`, `drift_20261214T221315Z` e `coverage_20261214T220441Z` em `reports/`. Os ensaios de 09/12 (§6.4, §7.3) e 07/12 (§7.3) ficam como comparação. A latência final da T20 (VM, modelos finais) entrou no §0 a 16/12.

Este relatório junta, para a avaliação e a defesa, o que está espalhado pelos documentos de cada tarefa. Resume e liga; os pormenores ficam lá:

| Documento | Conteúdo |
| :--- | :--- |
| `docs/data_contract.md` | Chaves, tempo, chegada observada, definições de atraso, corte temporal (T02, T06, T07) |
| `docs/cobertura_dados.md` | Volume, lacunas, qualidade dos dados, snapshot e congelamento (T09) |
| `docs/dicionario_dados.md` | Amostras, colunas, medianas e divisão treino/teste dos datasets (T11, T13) |
| `docs/modelos.md` | Modelos de ETA (T12) e de risco (T13), backtest (T18) |
| `docs/servico_inferencia.md` | Worker de inferência e alertas (T17, T16) |
| `docs/validacao.md` | Latência, frescura, resiliência, quotas e segredos (T20) |

## 0. Resumo

| Pergunta | Resultado final (teste de 11/12 03:00 a 14/12 00:13 UTC) | Onde |
| :--- | :--- | :--- |
| O ETA do modelo bate o Countdown da TfL? | Sim, no total e em todos os horizontes menos 15–20 min (empate). MAE 102,8 s contra 110,9 s (diferença −8,1 s, IC 95% [−10,2; −5,8]), nas 1,52 milhões de amostras com Countdown recente | §6.1 |
| E as regras simples? | Medianas + atraso dos autocarros da frente: 109,5 s; só medianas: 134,8 s. O modelo ganha 6,7 s [−9,0; −4,5] à melhor regra | §6.1 |
| O risco de atraso ordena bem os autocarros? | ROC AUC 0,798 (0,79–0,80 em cada linha); perda logarítmica 0,484 contra 0,585 da probabilidade constante. Subestima entre 0,2 e 0,7 (prevê 0,42 quando acontece 0,61) | §6.2 |
| Os alertas avisam a tempo? | Nos limiares da API (0,27 / 0,46): 85% dos episódios avisados, antecedência mediana de 14 min, 0,85 alertas falsos por hora de autocarro, FPR por relato 24%. Regra dos motivos da API: 91%, 15 min, 1,88 e 51% | §6.3 |
| Há drift? | Nos rótulos, não: eventos 27,5% → 27,1%. Nas features, só `day_type` (PSI 2,4): o treino de avaliação não tem fim de semana de dia e o teste é ¾ fim de semana. Aí o modelo perde para as regras de madrugada e de manhã cedo | §7.2 |
| O serviço responde a tempo? | Sim. Final na VM com os modelos finais (T20, 16/12): pedido ao BODS → previsão gravada p50 6,7 s, p95 10,4 s, p99 10,9 s; 99,69% dos 57 692 relatos em ≤ 30 s, em quase 24 h. Ensaios: 08/12 p95 8,1 s; 14/12 na VM (preliminar) p95 9,45 s | `validacao.md` §7.0 |

**Leitura.** Com uma semana de dados, o modelo de ETA continua à frente do Countdown e das regras, mas por menos do que no ensaio de 09/12 (−8 s contra −27 s). O teste final é mais difícil: é sobretudo fim de semana, que o treino de avaliação quase não viu. O risco ordena melhor do que no ensaio (ROC AUC 0,80 contra 0,75), mas fica pouco confiante nos riscos médios, por isso os limiares da API foram fixados em 0,27 / 0,46 e não em 0,50 / 0,75 (§6.3). O modelo de produção treinou com a semana toda, fim de semana incluído.

## 1. Objetivo e requisitos

O problema do Canvas (PL1): passageiros e gestores da rede de autocarros de Londres sem estimativas fiáveis de chegada nem aviso de perturbações. A capacidade prometida (Canvas D): **ETA em minutos** e **probabilidade de atraso** para os autocarros em serviço, com **alertas explicados** para os operadores.

| Evidência prometida (Canvas G, workbook) | Como se mede aqui | Estado |
| :--- | :--- | :--- |
| ETA mais exato (Canvas C) | MAE, viés e erro p90 contra a passagem observada, ao lado do Countdown e de duas regras, por linha e horizonte, com IC por bootstrap (`backtest.py`) | Medido (§6.1) |
| Precisão e recall (Canvas G) | Por relato e por episódio de atraso, na repetição dos alertas da API sobre o teste | Medido offline (§6.2–6.3); não em tempo real (§7.4) |
| Deteção antecipada, 15–30 min (Canvas C) | Horizonte do risco: 15 min (o limite inferior pedido); antecedência do primeiro alerta antes do início do episódio | Medido (§6.3) |
| Falsos positivos aceitáveis (Canvas G) | Alertas falsos por hora de autocarro e FPR por relato, contra a regra atual da API e "sempre em alerta" | Medido; "aceitável" não foi fixado com utilizadores |
| Latência e frescura (Canvas G, NFR-01) | `validation.py`: pedido → previsão gravada, idade das previsões servidas | Cumprido: p95 10,4 s na VM com os modelos finais (`validacao.md` §7.0) |
| Rastreabilidade (Canvas G, FR-07) | Cada previsão grava `model_version` (os dois modelos), `recorded_at`, `fetched_at` e `predicted_at` | Implementado |
| Métricas e drift do modelo (Canvas F) | `drift.py` offline, por dia de serviço e treino → teste | Offline (§7); registo contínuo em produção por fazer |
| Menos tempo de espera (Canvas C) | — | **Não medido:** sem horário por paragem nem dados de passageiros (§3.3) |
| Relatos SIRI-VM a cada ~30 s (Canvas H, ASM-01) | Intervalo entre relatos do mesmo autocarro | 49 s em mediana, p90 74 s (§2.3) |

Requisitos do workbook ligados ao ML: FR-04 (features em tempo real), FR-05 (ETA e risco) e FR-06 (alertas) estão implementados. ASM-01 (histórico suficiente): uma semana chega para bater o Countdown e as regras, e para um risco com ROC AUC 0,80; não chega para o fim de semana entrar no treino de avaliação (§7.2).

**Fora do âmbito** (decisão de 07/12/2026): meteorologia e eventos. O Canvas listava-os como dados suplementares.

## 2. Dados

### 2.1 Fontes

| Fonte | O que dá | Uso |
| :--- | :--- | :--- |
| BODS, SIRI-VM | Posição GPS de cada autocarro, pedida a cada 25 s | Trajetórias, passagens observadas, features |
| TfL, Route Sequence | Paragens (ATCO) e geometria de cada ramo | Posição na rota (matching, T06) |
| TfL, Arrivals (Countdown) | Previsões de chegada da TfL | Só como **referência** a bater, nunca como verdade |
| TfL, disrupções das linhas | Desvios, obras e incidentes anunciados | Contexto (explica relatos fora do percurso); não é feature |

Linhas piloto: 38, 73 e 158 (README §5). Licença OGL v3.0, com atribuição no dashboard; não há dados pessoais (`validacao.md` §5).

### 2.2 Período e congelamento

- Recolha contínua no PC de 06/12/2026 17:38 a 14/12 00:14 UTC (174,6 h).
- **Congelada no fim de domingo 13/12:** coletores parados às 00:14 UTC de 14/12 e snapshot `bus_data_20261214T001755Z.db` (1 908 MB), SHA-256 `3d95e2d710551f779f6537ba8c083a4893b0748fef2c49cecb53e51e77c1b929` (`reports/coverage_20261214T002631Z.md` §8). Todos os datasets, modelos e relatórios finais vêm dessa cópia, só para leitura (`cobertura_dados.md` §3).
- A semana tem dias úteis e um fim de semana completo, mas as falhas da recolha tiraram as manhãs de 09/12 e 10/12 e a tarde de 11/12 (§2.3).

### 2.3 Qualidade medida (semana completa; `reports/coverage_20261214T220441Z.md`, `cobertura_dados.md` §4)

- **Volume:** 342 156 relatos distintos (o BODS repete cada um 3,7 vezes em média), 10 102 viagens, 5,90 milhões de previsões Countdown. Dias completos (≥ 23 h de pedidos BODS): 07/12, 08/12, 12/12 e 13/12.
- **Tempo:**
  - intervalo entre relatos do mesmo autocarro: 49 s em mediana, p90 74 s, 2,6% acima de 180 s;
  - primeira receção 28 s depois da hora GPS em mediana (p99 47 s): 99,97% dos relatos chegam a tempo de ser previstos (limite de 300 s).
- **Matching:** 100% dos relatos; fora do percurso 5,8%, sobretudo nas linhas 38 (7,9%) e 73 (8,5%), por desvios que as disrupções da TfL confirmam.
- **Passagens:** 157 991; 93,8% das paragens percorridas têm passagem; 96,3% das passagens têm uma previsão Countdown com até 300 s para comparar.
- **Lacunas:** 14 com mais de 120 s, cerca de 33,4 h sem dados. Causas pelo registo de eventos do Windows:

  | Início (UTC) | Duração | Causa |
  | :--- | ---: | :--- |
  | 07/12 20:15 | 5,9 min | Corte de energia |
  | 09/12 04:58 | 8,0 h | Reinício do Windows Update |
  | 09/12 21:47 | 6,0 h | Suspensão (Modern Standby) depois de o carregador falhar |
  | 10/12 04:35 | 6,8 h | Ecrã azul 0x116 (controlador NVIDIA) |
  | 10/12 18:01 | 4,6 min | Ecrã azul 0x3B |
  | 10/12 19:26, 19:39, 22:09 | 10,2 min, 23,4 min, 4,1 min | Suspensão, carregador |
  | 10/12 22:23 | 5,1 h | Suspensão, carregador |
  | 11/12 08:07 | 6,5 h | Ecrã azul 0x116; recolha só retomada no início de sessão |
  | 12/12 02:03 | 3,4 min | Ecrã azul 0x3B |
  | 12/12 21:29, 13/12 16:24 | 4,6 min cada | Carregador falhou (mudança da fonte de energia) e o Wi-Fi caiu |
  | 13/12 23:42 | 2,0 min | Desconhecida (nenhum evento de energia ou rede) |

  Depois de 12/12 12:50 a suspensão ficou desligada e um watchdog reiniciava os coletores. Há também o silêncio noturno das linhas 38 e 73 (cerca de 01:45–04:45).

### 2.4 Cadeia e versões

| Passo | Código | Versão | Produz |
| :--- | :--- | :--- | :--- |
| Recolha | `collector.py`, `countdown.py` | — | `bus_data.db` |
| Posição na rota | `matcher.py` | t06.1 | `vehicle_matches` |
| Passagens observadas | `arrivals.py` | t07.1 | `observed_arrivals` |
| Features, alvos e divisão | `features.py` | t11.2 (risco t13.1) | `eta_*.csv.gz`, `risk_*.csv.gz`, `history_*.json` |
| Modelos | `eta_model.py`, `risk_model.py` | t12.1, t13.1 | `eta_*.joblib/json`, `risk_*.joblib/json` |
| Avaliação | `backtest.py`, `drift.py`, `coverage.py` | t18.1, t22.2, t09.1 | relatórios `.md` e `.json` |
| Serviço | `worker.py` | t17.1 | previsões na API |

Cada artefacto guarda as versões que o produziram, e os modelos guardam também o dataset e o histórico de origem (`modelos.md` §1.6).

### 2.5 Datasets

- **Avaliação** (`*_20261214T1217Z`, corte *S* = 11/12 03:00 UTC, dentro da falha noturna de 10–11/12, por isso nenhuma amostra atravessa o corte):
  - ETA: uma amostra por (relato GPS, paragem à frente com passagem observada até 30 min depois), cerca de 13 por relato: 2 269 555 de treino (06/12 a 10/12) e 1 610 466 de teste (sexta 11/12, sábado e domingo);
  - risco: uma amostra por relato: 153 566 de treino e 105 313 de teste.
- **Produção** (`*_20261214T1233Z`, `--test-frac 0`): todos os dados, 3 880 021 amostras de ETA e 258 879 relatos de risco; histórico `history_20261214T1233Z.json` com os dias de 06/12 a 13/12.
- Ensaio de 09/12, para comparação: 1 753 668 amostras de ETA e 117 358 relatos.
- Colunas, unidades e valores em falta: `dicionario_dados.md` §4 e §8.

## 3. Verdade observada e rótulos

### 3.1 Passagem observada (T07)

- A passagem numa paragem é **interpolada** entre os dois relatos da mesma viagem antes e depois dela. Se estão a mais de 180 s um do outro, a passagem é descartada; o intervalo fica guardado como incerteza (`target_gap_s`).
- Alvo do ETA: `eta_s` = passagem − instante do relato.
- O **Countdown não é a verdade**: é a previsão da TfL, avaliada contra as mesmas passagens, no mesmo autocarro, paragem e instante (`data_contract.md` §6).

### 3.2 Rótulo de risco

- **Evento de atraso** = o atraso do próprio autocarro nos 15 min seguintes ao relato passa de 120 s (`data_contract.md` §7, definição 5).
- Atraso = tempo decorrido na janela − mediana histórica do tempo para percorrer o mesmo troço, na mesma hora e tipo de dia.
- Janelas cortadas (viagem perdida, falha de relatos) são descartadas; a janela acaba no fim da rota, para o tempo parado no terminal não contar (`modelos.md` §2.2).
- O **início** de um episódio (`delay_onset_s`) é quando o atraso passa mesmo os 120 s; dá a antecedência dos alertas.

### 3.3 Limites da definição de atraso

1. **Não há horário por paragem.** O BODS só dá a hora de partida da origem, por isso "atraso" quer dizer **mais lento do que o habitual**, não "fora do horário". Não se calcula pontualidade nem tempo de espera em excesso (EWT).
2. **O habitual são as medianas do treino.** O rótulo muda com elas: uma tarde de dia útil medida contra medianas de domingo é quase toda "atrasada" (70% de eventos no ensaio de 07/12, §7.3). Com a semana completa e a t11.2, a taxa ficou em 27,5% no treino e 27,1% no teste, mas varia com o dia: 13,5% no domingo 13/12, 34,0% na sexta 11/12 (§7.2). O rótulo continua relativo ao período de treino.
3. **O limiar de 120 s** é uma convenção do projeto, não uma definição operacional da TfL (pergunta aberta do Canvas H).
4. **Autocarro parado conta como atraso,** mesmo sem passar paragens (trânsito, troca de motorista).
5. **Censura:** as janelas sem relatos suficientes saem do rótulo. As viagens interrompidas, que podem ser as mais perturbadas, ficam sub-representadas.

## 4. Features e ausência de fuga

- **ETA, 15 features:** posição (`stops_ahead`, `dist_to_stop_m`, `progress`), tempo (`hour`, `day_type`), estado do próprio autocarro (`avg_speed_kmh`, `segment_delay_s`, `departure_delay_s`), regularidade (`headway_s`, `headway_ratio`), medianas (`hist_travel_s`), autocarros da frente (`ahead_delay_s`, `ahead_coverage`), `line_ref` e `direction`.
- **Risco, 14 features:** as do relato e quatro da janela de 15 min (`window_median_s`, `window_stops`, `ahead_delay_window_s`, `ahead_coverage_window`).
- **Regras contra a fuga de dados** (`dicionario_dados.md` §3):
  - uma feature só usa o que é conhecido no instante do relato. Uma passagem só é conhecida no relato seguinte, não no instante em que acontece;
  - o `features.py` verifica isto em cada relato e o worker repete a verificação;
  - divisão **cronológica** no instante *S*: as amostras que atravessam *S* são descartadas, e as medianas usam só dados anteriores a *S*.
- **Medianas sem o dia da amostra (t11.2).** Até à t11.1, as medianas de uma amostra de treino incluíam a própria viagem. Por isso o treino parecia mais fácil do que o serviço: no ensaio de 08/12, o MAE de `hist_travel_s` nas amostras de treino era 93 s com as medianas da própria amostra e 205 s sem o seu dia. Os 205 s exageram, porque com só domingo e segunda cada dia é medido contra o outro tipo de dia; o das medianas + à frente ficou em 113 s nos dois casos. Agora cada amostra de treino usa as medianas sem o seu dia de serviço, como um relato em tempo real (`dicionario_dados.md` §5). No ensaio de 09/12, com os mesmos dados, o MAE do ETA no teste desceu de 101 para 93 s e o ROC AUC do risco subiu de 0,70 para 0,75 (§6.4).
- **O mesmo código no treino e no serviço:** o worker chama as mesmas funções (`report_features`, `target_features`, `risk_features`) com o `history_<data>.json` dos modelos (`servico_inferencia.md` §2).

## 5. Modelos e escolha

| | ETA (T12) | Risco (T13) |
| :--- | :--- | :--- |
| Algoritmo | `HistGradientBoostingRegressor`, perda absoluta | `HistGradientBoostingClassifier`, perda logarítmica |
| Alvo | `eta_s` (`direct`) ou `eta_s − hist_travel_s` (`residual`) | `delay_event` |
| Candidatos | 2 alvos × 3 predefinições (`light`, `medium`, `strong`) | 3 predefinições |
| Escolha | Menor MAE na validação | Maior ROC AUC na validação |
| Depois | Reajuste em todo o treino | Calibração isotónica na validação; limiares recomendados (F1 e F0,5) |
| Referências | Medianas; medianas + à frente; Countdown | Regra dos motivos da API; probabilidade constante; "sempre em alerta" |

- **Validação:** os últimos 20% do treino, no tempo. O teste só é usado uma vez, no fim (`modelos.md` §1.4).
- **Porquê gradient boosting em árvores:** aceita valores em falta e categorias sem preparação, é rápido em milhões de linhas, e é da família do LightGBM sem acrescentar uma dependência.
- **Modelos de avaliação e de produção:** os resultados citados são dos modelos de avaliação (treino antes de *S*). Os de produção repetem a mesma configuração com todos os dados, sem teste (`modelos.md` §1.7).

## 6. Resultados finais

Teste: de sexta-feira 11/12 03:00 a segunda 14/12 00:13 UTC: a manhã de sexta até às 08:07 e a tarde e noite desde as 14:37 (a recolha falhou entre as duas, §2.3), mais sábado e domingo completos. São 1 610 466 amostras de ETA em 2 668 viagens e 105 313 relatos de risco. Treino de 06/12 17:35 a 10/12 22:23: domingo à tarde e quatro dias úteis com falhas, medianas t11.2. Modelos de avaliação `eta_20261214T122452Z` (alvo direto, `light`) e `risk_20261214T122503Z` (`medium`, calibração isotónica); relatório `reports/backtest_20261214T220555Z.md`, com os limiares da API (0,27 / 0,46).

### 6.1 ETA

Subconjunto comum (1 523 616 amostras, 94,6%: modelo, regras e Countdown com até 300 s ao mesmo tempo), MAE em segundos:

| Grupo | Modelo | Medianas + à frente | Medianas | Countdown | Viés do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Todas | **102,8** | 109,5 | 134,8 | 110,9 | −40 |
| Linha 38 | **100,7** | 105,0 | 136,7 | 107,1 | −30 |
| Linha 73 | **95,7** | 107,0 | 133,4 | 112,7 | −26 |
| Linha 158 | **111,1** | 114,7 | 135,0 | 111,5 | −60 |
| 0–2 min | **19,3** | 22,9 | 21,2 | 27,8 | +4 |
| 2–5 min | **43,2** | 50,4 | 50,6 | 49,0 | −2 |
| 5–10 min | **74,4** | 81,1 | 92,8 | 80,2 | −16 |
| 10–15 min | **112,3** | 115,4 | 142,3 | 121,9 | −36 |
| 15–20 min | 148,4 | **147,5** | 187,0 | 147,9 | −47 |
| 20–30 min | **168,5** | 184,7 | 240,7 | 184,9 | −108 |

- **Modelo − Countdown** (IC 95%, bootstrap por viagem, 1 000 reamostragens):

  | Horizonte | ΔMAE | IC 95% |
  | :--- | ---: | ---: |
  | 0–2 min | −8,5 s | [−8,8; −8,1] |
  | 2–5 min | −5,8 s | [−6,4; −5,0] |
  | 5–10 min | −5,8 s | [−7,2; −4,6] |
  | 10–15 min | −9,6 s | [−12,1; −7,0] |
  | 15–20 min | +0,5 s | [−3,3; +4,4] |
  | 20–30 min | −16,4 s | [−21,0; −11,7] |
  | Total | −8,1 s | [−10,2; −5,8] |

- **Modelo − medianas + à frente:** −6,7 s [−9,0; −4,5] no total. A 15–20 min empatam (+0,9 s [−2,9; +4,6]).
- **Cada previsão na sua cobertura:** o modelo serve 100% das amostras com MAE 103,2 s (p90 do erro 239 s); o Countdown só 94,6% (sem previsão recente nas restantes).
- **Por linha:** o modelo ganha claramente na 73 (−17 s face ao Countdown) e na 38 (−6 s); na 158 empata (111,1 contra 111,5 s). A 158 passa a ser a mais difícil: 50% de eventos no sábado (§7.2).
- **Viés:** o modelo e o Countdown subestimam o tempo de viagem nos horizontes longos (−108 e −137 s a 20–30 min); o modelo menos.
- **Por tipo de dia e hora** (backtest §1.5):
  - **dias úteis** (sexta 11/12): o modelo ganha em quase todas as horas, por 10 a 50 s entre as 14 h e as 19 h;
  - **fim de semana:** ganha às 06 h, das 09 h às 11 h e das 15 h às 21 h; perde de madrugada (00–05 h), às 07–08 h (às 08 h, 144 s contra 85 s do Countdown e 102 s das medianas + à frente), às 13 h e às 22–23 h. O treino de avaliação não tem fim de semana de dia, por isso o fim de semana usa as medianas de dia útil da mesma hora; `hist_travel_s` é de longe a feature mais importante (+393 s de MAE se for baralhada).
- **Validação → teste:** MAE 87,9 s na validação (quarta e quinta) e 103,2 s no teste. A diferença vem do fim de semana; na sexta 11/12 o modelo fica em 94 s (§7.2).

### 6.2 Risco por relato

- Taxa do evento no teste 27,1% (27,5% no treino).
- ROC AUC 0,798 e precisão média 0,578. Por linha: 0,789 na 38, 0,790 na 73, 0,802 na 158. Na validação (quarta e quinta), 0,711.
- Perda logarítmica 0,484 contra 0,585 da probabilidade constante; Brier 19,6% melhor do que ela.
- **Calibração:** certa abaixo de 0,2 e acima de 0,7; entre as duas, **subestima**:

  | Probabilidade prevista | Relatos | Média prevista | Eventos observados |
  | :--- | ---: | ---: | ---: |
  | 0,0–0,1 | 30 410 | 5,3% | 5,1% |
  | 0,1–0,2 | 18 503 | 14,9% | 15,5% |
  | 0,2–0,3 | 27 581 | 22,8% | 28,8% |
  | 0,3–0,4 | 14 413 | 36,0% | 44,9% |
  | 0,4–0,5 | 8 137 | 42,0% | 61,1% |
  | 0,5–0,6 | 2 955 | 56,8% | 73,5% |
  | 0,6–0,7 | 2 758 | 64,7% | 77,5% |

  A calibração isotónica foi ajustada na validação (quarta e quinta, 29,9% de eventos), em que o modelo ordenava pior (ROC AUC 0,71). No teste ordena melhor, e as probabilidades altas ficam curtas. Por dia: sexta 29,5% previstos para 34,0% de eventos, sábado 21,6% para 32,5%, domingo 15,6% para 13,5%.
- **Relatos sinalizados:**

  | Regra | Sinalizados | Precisão | Recall | FPR |
  | :--- | ---: | ---: | ---: | ---: |
  | Modelo, limiar médio 0,27 (API e recomendado) | 32,9% | 53% | 64% | 21% |
  | Modelo, limiar alto recomendado na avaliação 0,38 | 14,6% | 66% | 36% | 7% |
  | Modelo, limiar 0,50 (o anterior da API) | 6,0% | 76% | 17% | 2% |
  | Regra dos motivos da API | 53,6% | 31% | 61% | 51% |

### 6.3 Alertas e limiares

O ciclo de vida dos alertas da API repetido por autocarro sobre o teste (`modelos.md` §3.4): 3 603 episódios de atraso em 1 509 horas de autocarro. O alerta abre no limiar médio; o alto só muda o nível.

| Fonte | Recall | Antecedência mediana | Falsos / hora | Precisão dos alertas | Precisão por relato | FPR por relato |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Modelo, limiar da API (0,27) | 85% | 828 s | 0,85 | 66% | 52% | 24% |
| Regra dos motivos da API | 91% | 900 s | 1,88 | 53% | 31% | 51% |
| Sempre em alerta (referência) | 100% | 900 s | 0,36 | 73% | 27% | 100% |

- **No limiar 0,27,** o modelo avisa 85% dos episódios, 81% com pelo menos 5 min de antecedência. Face à regra atual da API, tem metade da FPR por relato (24% contra 51%) e menos de metade dos alertas falsos por hora (0,85 contra 1,88), por 6 pontos de recall.
- **Por linha:** recall 81% na 38 e na 73, 92% na 158; 0,76 a 0,95 alertas falsos por hora.
- **Varrimento do teste** (só para informação; os limiares escolhem-se na validação): 0,30 dá recall 80% e FPR 20%; 0,40 dá 60% e 9%; 0,50 só 33% e 2%.
- **Escolha dos limiares (14/12):**
  - a avaliação recomendou 0,27 (máximo de F1) e 0,38 (máximo de F0,5) na sua validação; o modelo de produção, com a validação em 12–13/12, recomendou 0,27 e 0,46;
  - **ficaram 0,27 / 0,46** (`ALERT_RISK_MEDIUM`, `ALERT_RISK_HIGH`), os do modelo que está em serviço. Com esta calibração, 0,50 / 0,75 quase nunca abririam alertas (6% e 0,4% dos relatos no teste);
  - estão na VM desde 14/12 (`/health`).
- **"Sempre em alerta"** tem poucos alertas falsos por hora porque um alerta longo conta uma vez; só as métricas por relato o separam de um modelo seletivo.

### 6.4 Efeito da correção das medianas (t11.2)

Ensaio de 09/12 (não se repete na semana completa): os mesmos dados e a mesma divisão, com e sem `--in-sample-medians` (`modelos.md` §3.7):

| | t11.1 (medianas com o próprio dia) | t11.2 |
| :--- | ---: | ---: |
| ETA: MAE na validação → teste | 80,5 → 101,1 s | 92,0 → 92,6 s |
| ETA: modelo − Countdown | −18,5 s | −27,0 s |
| Risco: ROC AUC | 0,703 | 0,749 |
| Risco: probabilidade média / eventos no teste | 21–27% / 33–36% | 33–36% / 33–36% |

- **Validação fiável:** com a t11.1, a validação prometia 20 s menos de erro do que o teste deu; com a t11.2, coincide.
- **Usa os atrasos atuais:** o modelo apoia-se mais no atraso dos autocarros da frente e menos nas medianas.
- **Calibração:** o risco deixa de subestimar os eventos.

## 7. Drift

### 7.1 O que se mede

`Demo/drift.py` (t22.2) lê os modelos de avaliação e **todas** as linhas dos seus datasets, sem reajustar nada:

- **Por dia de serviço** (04:00–04:00 de Londres) e parte (um dia cortado pelo início do teste dá duas linhas):
  - ETA: MAE das duas regras e do Countdown em todas as linhas; viés das medianas; o modelo só no teste;
  - risco: taxa de eventos, `future_delay_s` (mediana e p90); o modelo só no teste (probabilidade média, perda logarítmica, ROC AUC).
- **Por linha, dia e parte:** taxa de eventos e MAE das medianas + à frente.
- **Treino → teste:** para cada feature e rótulo, a média, a mediana, a parte em falta e o **PSI** (índice de estabilidade da população): 10 intervalos pelos quantis do treino, mais um abaixo do mínimo, um acima do máximo e um para valores em falta. Leitura habitual: < 0,10 estável, 0,10–0,25 moderada, ≥ 0,25 significativa.

Com as medianas sem o dia da amostra (t11.2), o erro das regras nos dias de treino mede-se fora do próprio dia, e todos os dias ficam comparáveis. Com datasets t11.1, o relatório avisa que nos dias de treino esse erro parece menor.

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/drift.py                         # modelos de avaliação mais recentes
python Demo/drift.py --out-dir reports       # execução final, que fica no repositório
```

### 7.2 Resultado final: dias úteis → sexta e fim de semana

Modelos de avaliação `eta_20261214T122452Z` e `risk_20261214T122503Z`; relatório `reports/drift_20261214T221315Z.md` (t22.2).

| Dia, parte | Amostras ETA | MAE medianas | Viés medianas | MAE med. + à frente | MAE modelo | Eventos | Prob. média do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 06/12 (dom), treino | 196 559 | 106 | +16 | 107 | — | 16,6% | — |
| 07/12 (seg), treino | 678 791 | 109 | −17 | 118 | — | 23,5% | — |
| 08/12 (ter), treino | 696 113 | 108 | −60 | 116 | — | 29,6% | — |
| 09/12 (qua), treino | 315 056 | 109 | −63 | 123 | — | 32,9% | — |
| 10/12 (qui), treino | 383 036 | 105 | −58 | 121 | — | 30,7% | — |
| 11/12 (sex), teste | 450 194 | 113 | −66 | 117 | 94 | 34,0% | 29,5% |
| 12/12 (sáb), teste | 636 846 | 151 | −35 | 115 | 117 | 32,5% | 21,6% |
| 13/12 (dom), teste | 522 669 | 139 | +63 | 102 | 94 | 13,5% | 15,6% |

A noite de quinta para sexta antes das 04:00 (início do dia de serviço) conta como 10/12, teste: 757 amostras, de fora por serem poucas.

- **Sexta (dia útil, como o treino):** o modelo erra 94 s, perto da validação (88 s); as medianas subestimam 66 s, como nos dias úteis do treino.
- **Fim de semana, o que o treino não viu de dia:**
  - as medianas de dia útil erram muito: 151 s no sábado e 139 s no domingo; o sábado é mais lento do que elas (viés −35 s), o domingo mais rápido (+63 s);
  - as medianas + à frente corrigem quase tudo (115 e 102 s), porque usam o atraso atual dos autocarros da frente;
  - o modelo fica em 117 s no sábado (pior do que as medianas + à frente) e 94 s no domingo.
- **O rótulo muda com o dia:** eventos 34% na sexta, 32,5% no sábado e 13,5% no domingo. No sábado a linha 158 chega a 50% de eventos (contra 25% nos dias úteis do treino); no domingo a 38 desce a 9%.
- **Efeito no risco:** ROC AUC 0,72 na sexta, 0,83 no sábado e 0,78 no domingo. No sábado o modelo prevê 21,6% em média para 32,5% de eventos: subestima, como na §6.2. No domingo acerta (15,6% para 13,5%).
- **Treino → teste:**
  - só `day_type` muda de forma significativa (PSI 2,38 no ETA, 2,39 no risco): o fim de semana passa de 7% das amostras de treino para 74% das de teste;
  - `ahead_delay_window_s` muda pouco (PSI 0,11; mediana 11 → 2 s); todas as outras features ficam abaixo de 0,10, `hour` em 0,04;
  - rótulos estáveis no total: eventos 27,5% → 27,1% (PSI 0,000), `future_delay_s` mediano 32 → 14 s (0,09), `eta_s` 0,001.
- **Leitura:** não houve deriva da taxa de eventos no total (o contrário do ensaio de 07/12, §7.3), mas houve mudança do tipo de dia, e é aí que o modelo perde para as regras. O modelo de produção já treinou com o fim de semana de 12–13/12.
- **Correção do `drift.py` (t22.2):** na t22.1 o PSI de uma feature com valores repetidos podia sair a zero. Com menos de 10% de uns, todos os quantis de `day_type` são 0 e a t22.1 juntava 0 e 1 no mesmo intervalo: dava PSI 0,000 para a mudança de 7% para 74%. Agora cada intervalo inclui o seu quantil superior (`Demo/tests/test_drift.py`). Os ensaios de 09/12 e 07/12 foram feitos com a t22.1. Neles o fim de semana passava de 10% do treino, por isso o PSI de `day_type` já era calculado bem.

### 7.3 Ensaios de 09/12 e 07/12 (não finais)

**Ensaio de 09/12: dias úteis → dias úteis.** Modelos `eta_20261209T181459Z` e `risk_20261209T181516Z` (medianas t11.2); relatório `drift_20261209T181814Z`.

| Dia, parte | Amostras ETA | MAE medianas | Viés medianas | MAE med. + à frente | MAE modelo | Eventos | Prob. média do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 06/12 (dom), treino | 196 559 | 122 | +17 | 111 | — | 18,8% | — |
| 07/12 (seg), treino | 678 791 | 128 | −40 | 120 | — | 32,6% | — |
| 08/12 (ter), treino | 404 458 | 114 | −68 | 118 | — | 32,6% | — |
| 08/12 (ter), teste | 282 517 | 115 | −59 | 114 | 92 | 32,8% | 33,0% |
| 09/12 (qua), teste | 191 343 | 120 | −59 | 122 | 93 | 35,6% | 36,3% |

- **Todos os dias comparáveis.** Com a t11.2, os dias de treino medem-se sem o próprio dia, e o erro das medianas fica ao nível do teste (114–128 s). Com as medianas t11.1 nos mesmos dados, os dias de treino pareciam mais fáceis (84–97 s; `drift_20261209T181838Z`).
- **O tipo de dia ainda muda o rótulo.**
  - Domingo: 19% de eventos e viés +17 s (mais rápido do que as medianas, que vêm sobretudo de dias úteis).
  - Dias úteis: 33–36% de eventos e viés de −40 a −68 s.
  - Na semana completa haverá dois fins de semana no treino.
- **Por linha:** a 38 tem mais eventos (34% na terça à tarde, 47% na quarta), com o desvio de St John Street ativo durante todo o teste.
- **Treino → teste:**
  - só `hour` (PSI 3,06) e `day_type` (0,96) mudam, pela própria divisão: o teste começa às 16 h de um dia útil e não tem fim de semana;
  - todas as outras features ficam abaixo de 0,05;
  - rótulos estáveis: eventos 30,6% → 34,0% (PSI 0,005), `future_delay_s` mediano 39 → 58 s (0,03), `eta_s` 0,000.
- **Efeito no risco:** a probabilidade média segue a taxa de eventos em cada dia de teste; ROC AUC 0,76 e 0,73.

**Ensaio de 07/12: domingo → segunda à tarde.** Modelos `eta_20261207T155232Z` e `risk_20261207T155239Z` (medianas t11.1, treino só com domingo e a manhã de segunda). Fica como exemplo do que o drift faz aos modelos.

| Dia, parte | Amostras ETA | MAE medianas | Viés medianas | MAE med. + à frente | MAE modelo | Eventos | Prob. média do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 06/12 (dom), treino | 196 559 | 89 | −21 | 106 | — | 21,2% | — |
| 07/12 (seg), treino | 225 123 | 95 | −47 | 114 | — | 26,4% | — |
| 07/12 (seg), teste | 153 553 | 188 | −182 | 118 | 141 | 69,7% | 24,7% |

- **Mudança de período, não só de dia.** A segunda de manhã (treino) é pouco mais lenta do que domingo. A tarde (teste) é muito mais: as medianas subestimam 182 s em média e a taxa de eventos triplica. A linha 38 passa de 40% de eventos de manhã para 86% à tarde.
- **As medianas + à frente aguentam** (106 → 118 s): o atraso atual dos autocarros da frente corrige quase todo o viés. Por isso são a regra a bater.
- **Treino → teste, features do ETA com PSI ≥ 0,25:**
  - `hour` e `day_type`, pela própria divisão: o teste é só tarde de dia útil;
  - `segment_delay_s`, `ahead_delay_s` e `headway_ratio`: os atrasos medidos face às medianas são os que mais mudam, porque as medianas são de domingo.
- **Rótulos:** `future_delay_s` mediano 32 → 188 s e eventos 24% → 70% (PSI 1,37 e 0,91). `eta_s` fica estável (PSI 0,002): a distância às paragens não muda, só a velocidade.
- **Efeito no risco:** o modelo ordena bem (ROC AUC 0,70), mas prevê 25% em média quando acontecem 70%. É deriva da taxa (*prior shift*), que a calibração na validação não pode antecipar.
- **O que mudou a 09/12:** dois dias úteis no treino e as medianas t11.2. A semana completa traz o fim de semana de 12–13/12, que este ensaio ainda não testa.

### 7.4 Em produção

- **O que fica registado** em cada previsão (FR-07): `model_version`, `recorded_at`, `fetched_at`, `predicted_at`, ETA, risco e as três features que explicam os alertas (velocidade, atraso no segmento, rácio de headway). O worker regista o estado de cada ciclo (`servico_inferencia.md` §2).
- **O que não é medido em tempo real:** o erro das previsões. As passagens observadas só se conhecem depois, e o serviço não as compara com as previsões.
- **Proposta (fora do prazo):** um trabalho diário que junte as previsões gravadas às passagens observadas da base do serviço e calcule o MAE por linha e dia, a taxa de eventos contra o risco médio previsto, e o PSI das três features registadas face ao treino. É o mesmo cálculo do `drift.py`, sobre o serviço em vez do teste.

### 7.5 Mitigação

- **Modelo de produção com a semana completa:** cada hora vista em dias úteis e fim de semana (12–13/12), que o modelo de avaliação não viu de dia (§7.2).
- **Medianas sem o dia da amostra (t11.2):** o modelo aprende a usar os atrasos atuais (`ahead_delay_s`, `segment_delay_s`) em vez de confiar nas medianas.
- **Limiares escolhidos na validação**, nunca no teste.
- **Próximos passos** (fora do prazo): retreino periódico com uma janela móvel, calibração por tipo de dia, e o registo contínuo da §7.4.

## 8. Limitações

- **Período curto:** uma semana, sem feriados nem tempo extremo; o início de dezembro pode não representar o resto do ano.
- **Avaliação sem fim de semana no treino:** as falhas da recolha (§2.3) obrigaram a pôr o corte a 11/12; o treino de avaliação tem só uma tarde de domingo, e o teste é ¾ fim de semana. Os números finais medem por isso um caso mais difícil do que o modelo de produção enfrenta.
- **Risco pouco confiante nos riscos médios:** a calibração da validação subestima os eventos entre 0,2 e 0,7 no teste (§6.2); os limiares da API foram ajustados a isso (§6.3).
- **Verdade interpolada:** as passagens são interpoladas entre relatos com 49 s de intervalo mediano, não registos de chegada (`modelos.md` §3.6).
- **Atraso relativo às medianas,** sem horário por paragem (§3.3).
- **Desvios:** o matching usa só a topologia TfL mais recente; relatos de autocarros desviados ficam fora do percurso e não dão passagens (`cobertura_dados.md` §6).
- **Uma só chave BODS** e dois coletores durante a recolha de treino: 43% dos pedidos a menos de 5 s do anterior, sem nenhum 429 (`validacao.md` §4).
- **Arranque a frio no serviço:** sem histórico recente, faltam headways e atrasos da frente na primeira meia hora (`servico_inferencia.md` §8).
- **Drift não monitorizado em produção** (§7.4).
- **Meteorologia e eventos** fora do âmbito: não há features para eles.

## 9. Reprodutibilidade

Procedimento final (`cobertura_dados.md` §3), sempre sobre o snapshot e com `--no-match`:

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
$snap = "C:\IACD_data\snapshots\bus_data_20261214T001755Z.db"
$m = "C:\IACD_data\models"
python Demo/coverage.py --snapshot C:\IACD_data\snapshots                                    # 14/12 00:17 UTC
python Demo/features.py --db $snap --no-match --split-at 2026-12-11T03:00:00Z                # avaliação: *_20261214T1217Z
python Demo/eta_model.py --dataset <eta_…1217Z>;  python Demo/risk_model.py --dataset <risk_…1217Z>
python Demo/features.py --db $snap --no-match --test-frac 0                                   # produção: *_20261214T1233Z
python Demo/eta_model.py --dataset <eta_…1233Z> --from $m\eta_20261214T122452Z.json          # idem para o risco
python Demo/backtest.py --db $snap --eta-model $m\eta_20261214T122452Z.json --risk-model $m\risk_20261214T122503Z.json --medium 0.27 --high 0.46 --out-dir reports
python Demo/drift.py --eta-model $m\eta_20261214T122452Z.json --risk-model $m\risk_20261214T122503Z.json --out-dir reports
python Demo/coverage.py --db $snap --out-dir reports
```

- **Artefactos:** o snapshot e o seu `.sha256` (guardados em `C:\IACD_data\snapshots\`, fora do Git pelo tamanho); datasets e históricos em `datasets/`; modelos em `models/`; os relatórios finais em `reports/`, no repositório.
- **Identificação:** o hash do snapshot aparece no relatório de cobertura; cada modelo grava o dataset, o histórico, as versões do código e das bibliotecas.
- **Bibliotecas:** scikit-learn 1.9.1 e joblib 1.6.0 fixadas em `requirements.txt` (um modelo gravado só abre com as mesmas versões).
- **Aleatoriedade:** `random_state=0` nos modelos e `--seed 0` no bootstrap.

## 10. Explicação para a defesa

- **Porque não usar o Countdown como verdade?** É uma previsão da TfL. A verdade são as passagens observadas no GPS; o Countdown é avaliado contra elas, como o nosso modelo.
- **Porque é que o "atraso" não é face ao horário?** O BODS não dá horário por paragem, e nas linhas de alta frequência a TfL gere intervalos, não horários. Medimos "mais lento do que o habitual" e dizemo-lo assim.
- **Como se evita a fuga de dados?** Divisão cronológica, amostras que atravessam o corte descartadas, medianas só do treino e sem o dia da própria amostra, e uma verificação em cada relato de que nenhuma informação é posterior a ele.
- **Porque é que o modelo perdia para o Countdown nos horizontes longos no primeiro ensaio?** A 07/12 treinou com domingo e testou numa tarde de dia útil (§7.3). A 09/12, com dois dias úteis no treino e as medianas t11.2, ganhava em todos os horizontes. No teste final ganha em todos menos 15–20 min, onde empata (§6.1).
- **Para que serve o modelo, se as medianas + à frente são tão boas?** No teste final erra menos 6,7 s do que elas no total e 16 s a 20–30 min. Ao fim de semana, que o treino de avaliação não viu de dia, as regras ganham-lhe de madrugada e de manhã (§6.1). Dizemo-lo: o backtest compara sempre com as regras. O modelo é a única forma de juntar posição, hora, regularidade e atrasos num só número, e o de produção já viu o fim de semana.
- **Porque calibrar?** A API abre alertas por limiares de probabilidade; uma probabilidade de 0,5 deve querer dizer metade dos casos. A calibração da validação não chegou para o teste (subestima entre 0,2 e 0,7), por isso o limiar médio é 0,27 e não 0,50 (§6.3).
- **Porque gradient boosting e não uma rede neuronal ou um modelo de séries temporais?** Dados tabulares com valores em falta, uma semana de histórico e a necessidade de treinar em minutos e explicar por importância das features.
- **Porque 15 min e não 30?** É o limite inferior do pedido no Canvas. Com 15 min, um quarto das janelas já acaba no fim da rota (`modelos.md` §2.7); com 30, mais janelas ficariam cortadas e sairiam do rótulo. E o erro do ETA cresce depressa depois dos 15 min (§6.1).
- **O que acontece quando o comportamento muda?** O `drift.py` mostra-o por dia e entre treino e teste; em produção falta o registo contínuo do erro (§7.4).
- **O que faríamos a seguir?** Mais semanas de dados, retreino periódico, calibração por tipo de dia, monitorização do erro em produção e, se houver, um horário por paragem.

## 11. Números a atualizar

| Quando | Secção | Fonte | Estado |
| :--- | :--- | :--- | :--- |
| 09/12 | §6.4 e `modelos.md` §3.7: efeito da t11.2 | `features.py` com e sem `--in-sample-medians`, `eta_model.py`, `risk_model.py`, `backtest.py` | Feito (ensaio de 09/12) |
| 09/12 | §0, §2.3, §2.5, §6, §7.3: ensaio de 09/12 | `coverage.py`, `backtest.py` e `drift.py` sobre o snapshot de desenvolvimento | Feito (substituído pelos finais, exceto §6.4 e §7.3) |
| 14/12 | §0, §6.1–6.3 | `reports/backtest_20261214T220555Z.md` | Feito |
| — | §6.4 | Mantém o ensaio de 09/12 (a comparação t11.1/t11.2 não se repete) | — |
| 14/12 | §7.2 | `reports/drift_20261214T221315Z.md` (t22.2); ensaios de 09/12 e 07/12 na §7.3 | Feito |
| 14/12 | §2.2–2.5: volume, qualidade, lacunas, hash do snapshot, tamanho dos datasets | `reports/coverage_20261214T220441Z.md` e `coverage_20261214T002631Z.md` (hash); JSON dos modelos | Feito |
| 16/12 | §0 (latência) | Medição final na VM (T20), `validacao.md` §7.0 | Feito |
| 14/12 | Estado no topo | — | Feito |
