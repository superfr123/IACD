# Relatório de ML e dados (T22)

> **Estado a 09/12/2026.** O texto está completo; os números são do **ensaio de 09/12/2026** (dados de 06/12 17:35 a 09/12 18:06 UTC, teste de terça-feira 08/12 16:00 em diante, medianas t11.2) e **não são finais**. O ensaio de 07/12 (domingo → segunda) fica na §7.2 como exemplo de drift. Os finais saem dos modelos treinados a 14/12 sobre o snapshot congelado e dos relatórios de 15/12. A lista do que muda está na §11.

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

| Pergunta | Ensaio 09/12 (não final) | Onde |
| :--- | :--- | :--- |
| O ETA do modelo bate o Countdown da TfL? | Sim, em todos os horizontes: de −9 s de MAE a 0–2 min a −50 s a 20–30 min. No total, MAE 92 s contra 119 s (diferença −27 s, IC 95% [−31; −23]) | §6.1 |
| E as regras simples? | Medianas + atraso dos autocarros da frente: 115 s; só medianas: 116 s. O modelo ganha-lhes 23 s | §6.1 |
| O risco de atraso ordena bem os autocarros? | ROC AUC 0,75, e as probabilidades estão calibradas: 33–36% previstos em média para 33–36% de eventos | §6.2 |
| Os alertas avisam a tempo? | No limiar 0,50 da API: 68% dos episódios avisados, antecedência mediana de 12 min, 0,57 alertas falsos por hora de autocarro, FPR por relato 15%. Regra atual da API: 90%, 15 min, 1,35 e 56% | §6.3 |
| Há drift? | Pouco entre dias úteis: eventos 31% → 34%, PSI dos rótulos ≤ 0,03. No ensaio de 07/12 (domingo → segunda) foi forte: eventos de 21% para 70% | §7.2 |
| O serviço responde a tempo? | Do pedido ao BODS à previsão gravada: p95 8,1 s; 99,5% dos relatos em ≤ 30 s (NFR-01) | `validacao.md` §7.1 |

**Leitura.** Com dois dias úteis no treino e as medianas sem o dia da amostra (t11.2), o modelo de ETA ganha ao Countdown e às regras em todos os horizontes, e o risco fica calibrado. No ensaio de 07/12, só com domingo no treino, o modelo perdia depois dos 10 min e o risco previa 25% quando aconteciam 70%. O teste de 09/12 ainda não tem manhãs nem fim de semana; a semana completa (14/12) diz se o resultado se mantém.

## 1. Objetivo e requisitos

O problema do Canvas (PL1): passageiros e gestores da rede de autocarros de Londres sem estimativas fiáveis de chegada nem aviso de perturbações. A capacidade prometida (Canvas D): **ETA em minutos** e **probabilidade de atraso** para os autocarros em serviço, com **alertas explicados** para os operadores.

| Evidência prometida (Canvas G, workbook) | Como se mede aqui | Estado |
| :--- | :--- | :--- |
| ETA mais exato (Canvas C) | MAE, viés e erro p90 contra a passagem observada, ao lado do Countdown e de duas regras, por linha e horizonte, com IC por bootstrap (`backtest.py`) | Medido (§6.1) |
| Precisão e recall (Canvas G) | Por relato e por episódio de atraso, na repetição dos alertas da API sobre o teste | Medido offline (§6.2–6.3); não em tempo real (§7.3) |
| Deteção antecipada, 15–30 min (Canvas C) | Horizonte do risco: 15 min (o limite inferior pedido); antecedência do primeiro alerta antes do início do episódio | Medido (§6.3) |
| Falsos positivos aceitáveis (Canvas G) | Alertas falsos por hora de autocarro e FPR por relato, contra a regra atual da API e "sempre em alerta" | Medido; "aceitável" não foi fixado com utilizadores |
| Latência e frescura (Canvas G, NFR-01) | `validation.py`: pedido → previsão gravada, idade das previsões servidas | Cumprido no ensaio (`validacao.md`) |
| Rastreabilidade (Canvas G, FR-07) | Cada previsão grava `model_version` (os dois modelos), `recorded_at`, `fetched_at` e `predicted_at` | Implementado |
| Métricas e drift do modelo (Canvas F) | `drift.py` offline, por dia de serviço e treino → teste | Offline (§7); registo contínuo em produção por fazer |
| Menos tempo de espera (Canvas C) | — | **Não medido:** sem horário por paragem nem dados de passageiros (§3.3) |
| Relatos SIRI-VM a cada ~30 s (Canvas H, ASM-01) | Intervalo entre relatos do mesmo autocarro | 49 s em mediana, p90 76 s (§2.3) |

Requisitos do workbook ligados ao ML: FR-04 (features em tempo real), FR-05 (ETA e risco) e FR-06 (alertas) estão implementados; ASM-01 (histórico suficiente) valida-se com os resultados finais.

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

- Recolha contínua no PC desde 06/12/2026 17:38 UTC.
- **Congelada no fim de domingo 13/12** (14/12 00:00 UTC): snapshot da base com SHA-256 (`coverage.py --snapshot`). Daí em diante, todos os datasets e modelos finais vêm dessa cópia, só para leitura (`cobertura_dados.md` §3).
- Uma semana cobre cada hora em dias úteis e fim de semana. O ensaio de 07/12 tinha só domingo e meia segunda-feira.

### 2.3 Qualidade medida (ensaio de 09/12, 72,5 h; `cobertura_dados.md` §4)

- **Volume:** 157 998 relatos distintos (o BODS repete cada um 3,7 vezes em média), 4 574 viagens, 2,66 milhões de previsões Countdown.
- **Tempo:**
  - intervalo entre relatos do mesmo autocarro: 49 s em mediana, p90 76 s, 2,5% acima de 180 s;
  - primeira receção 28 s depois da hora GPS em mediana (p99 49 s): 99,99% dos relatos chegam a tempo de ser previstos (limite de 300 s).
- **Matching:** 100% dos relatos; fora do percurso 6,6%, sobretudo nas linhas 38 (9,6%) e 73 (9,8%), por desvios que as disrupções da TfL confirmam.
- **Passagens:** 92,9% das paragens percorridas têm passagem; 96,0% das passagens têm uma previsão Countdown com até 300 s para comparar.
- **Lacunas:** 2 na recolha:
  - 5,9 min a 07/12 20:15 (corte de energia);
  - 8,0 h a 09/12, de 04:58 a 13:00 UTC (reinício do PC). Por isso o ensaio de 09/12 não tem a manhã de quarta-feira.

  Há também o silêncio noturno das linhas 38 e 73 (cerca de 01:45–04:45).

### 2.4 Cadeia e versões

| Passo | Código | Versão | Produz |
| :--- | :--- | :--- | :--- |
| Recolha | `collector.py`, `countdown.py` | — | `bus_data.db` |
| Posição na rota | `matcher.py` | t06.1 | `vehicle_matches` |
| Passagens observadas | `arrivals.py` | t07.1 | `observed_arrivals` |
| Features, alvos e divisão | `features.py` | t11.2 (risco t13.1) | `eta_*.csv.gz`, `risk_*.csv.gz`, `history_*.json` |
| Modelos | `eta_model.py`, `risk_model.py` | t12.1, t13.1 | `eta_*.joblib/json`, `risk_*.joblib/json` |
| Avaliação | `backtest.py`, `drift.py`, `coverage.py` | t18.1, t22.1, t09.1 | relatórios `.md` e `.json` |
| Serviço | `worker.py` | t17.1 | previsões na API |

Cada artefacto guarda as versões que o produziram, e os modelos guardam também o dataset e o histórico de origem (`modelos.md` §1.6).

### 2.5 Datasets

- **ETA:** uma amostra por (relato GPS, paragem à frente com passagem observada até 30 min depois), cerca de 13 por relato. Ensaio de 09/12: 1 753 668 amostras (1 279 808 de treino e 473 860 de teste).
- **Risco:** uma amostra por relato. Ensaio de 09/12: 117 358 relatos (84 177 de treino e 33 181 de teste).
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
2. **O habitual são as medianas do treino.** O rótulo muda com elas: uma tarde de dia útil medida contra medianas de domingo é quase toda "atrasada" (70% de eventos no ensaio de 07/12, §7.2). Com dois dias úteis no treino e a t11.2, a taxa ficou em 31% no treino e 34% no teste (ensaio de 09/12), mas o rótulo continua relativo ao período de treino.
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

## 6. Resultados (ensaio 09/12, não finais)

Teste: de terça-feira 08/12 16:00 a quarta-feira 09/12 18:06 UTC, só dias úteis à tarde e à noite (a manhã de 09/12 perdeu-se, §2.3); 473 860 amostras de ETA em 896 viagens, 33 181 relatos de risco. Treino de 06/12 17:35 a 08/12 16:00: uma tarde de domingo e um dia e meio de dias úteis, medianas t11.2. Modelos `eta_20261209T181459Z` (residual/medium) e `risk_20261209T181516Z` (strong); relatório `backtest_20261209T181803Z` (`modelos.md` §3.7).

### 6.1 ETA

Subconjunto comum (444 658 amostras: modelo, regras e Countdown com até 300 s ao mesmo tempo), MAE em segundos:

| Grupo | Modelo | Medianas + à frente | Medianas | Countdown | Viés do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Todas | **92** | 115 | 116 | 119 | −12 |
| Linha 38 | **98** | 123 | 118 | 132 | −18 |
| Linha 73 | **103** | 128 | 132 | 143 | −28 |
| Linha 158 | **81** | 102 | 102 | 95 | +3 |
| 0–2 min | 21 | 23 | **20** | 30 | +11 |
| 2–5 min | **44** | 52 | **44** | 54 | +11 |
| 5–10 min | **72** | 85 | 77 | 88 | +13 |
| 10–15 min | **99** | 120 | 117 | 129 | +9 |
| 15–20 min | **125** | 156 | 155 | 158 | −7 |
| 20–30 min | **145** | 193 | 212 | 195 | −80 |

- **Modelo − Countdown** (IC 95%, bootstrap por viagem):

  | Horizonte | ΔMAE | IC 95% |
  | :--- | ---: | ---: |
  | 0–2 min | −8,9 s | [−9,6; −8,2] |
  | 2–5 min | −10,2 s | [−11,3; −9,2] |
  | 5–10 min | −16,1 s | [−18,2; −13,8] |
  | 10–15 min | −30,2 s | [−34,2; −25,7] |
  | 15–20 min | −32,8 s | [−38,6; −26,5] |
  | 20–30 min | −49,5 s | [−57,1; −41,8] |
  | Total | −27,0 s | [−30,6; −23,3] |

- **Modelo − medianas + à frente:** −23,1 s [−25,1; −20,9] no total. Só a 0–2 min as medianas sozinhas empatam com o modelo.
- **Por linha:** a 73 continua a mais difícil, e é aí que o Countdown mais perde (143 s, viés −106 s). Na 158 o Countdown é bom (95 s), mas o modelo ganha-lhe na mesma.
- **Viés:** o modelo quase não tem viés até 20 min. A 20–30 min subestima 80 s, e o Countdown 132 s.
- **Por hora:** o modelo ganha das 13 h às 00 h e às 04 h. Perde de madrugada (01–03 h, poucos autocarros, quase só a linha 158): por exemplo, 104 s contra 64 s do Countdown às 03 h.

### 6.2 Risco por relato

- Taxa do evento no teste 34,0% (30,6% no treino).
- ROC AUC 0,749 e precisão média 0,584. Por linha: 0,70 na 38, 0,77 na 73, 0,75 na 158.
- **Calibrado:**
  - perda logarítmica 0,567 contra 0,644 da probabilidade constante; Brier 17% melhor do que ela;
  - probabilidade média prevista 33,0% e 36,3% para 32,8% e 35,6% de eventos, em 08/12 e 09/12.
- **Relatos sinalizados:**

  | Regra | Sinalizados | Precisão | Recall | FPR |
  | :--- | ---: | ---: | ---: | ---: |
  | Modelo, limiar 0,50 da API | 23% | 62% | 43% | 13% |
  | Modelo, limiar recomendado 0,26 | 62% | 46% | 84% | 51% |
  | Regra dos motivos da API | 57% | 36% | 60% | 56% |

### 6.3 Alertas

O ciclo de vida dos alertas da API repetido por autocarro sobre o teste (`modelos.md` §3.4): 1 680 episódios de atraso em 518 horas de autocarro.

| Fonte | Recall | Antecedência mediana | Falsos / hora | Precisão por relato | FPR por relato |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Modelo, limiar da API (0,50) | 68% | 714 s | 0,57 | 61% | 15% |
| Modelo, limiar recomendado (0,26) | 97% | 900 s | 0,40 | 42% | 65% |
| Regra dos motivos da API | 90% | 900 s | 1,35 | 36% | 56% |
| Sempre em alerta (referência) | 100% | 900 s | 0,13 | 34% | 100% |

- **No limiar 0,50 da API,** o modelo é a opção equilibrada face à regra atual da API:
  - FPR por relato 15% contra 56%;
  - menos de metade dos alertas falsos por hora (0,57 contra 1,35);
  - em troca, avisa 68% dos episódios em vez de 90%.
- **Por linha, no limiar 0,50:** recall 76% na 38, 66% na 73 e 64% na 158.
- **Limiar recomendado (0,26, o máximo de F1 na validação):** avisa quase tudo, mas deixa os autocarros em alerta em 74% dos relatos. Com 34% de eventos, o F1 favorece o recall.
- **Limiar alto recomendado (0,39, F0,5):** no varrimento do teste, 0,40 dá recall 87%, 0,72 alertas falsos por hora e FPR 32%. Só para informação: os limiares escolhem-se na validação, nunca no teste.
- **Escolha final:** os limiares da API fixam-se depois do treino final, a 14/12 (T16).
- **"Sempre em alerta"** tem poucos alertas falsos por hora porque um alerta longo conta uma vez; só as métricas por relato o separam de um modelo seletivo.

### 6.4 Efeito da correção das medianas (t11.2)

Os mesmos dados e a mesma divisão, com e sem `--in-sample-medians` (`modelos.md` §3.7):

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

`Demo/drift.py` (t22.1) lê os modelos de avaliação e **todas** as linhas dos seus datasets, sem reajustar nada:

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

### 7.2 Ensaios de 09/12 e 07/12 (não finais)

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

### 7.3 Em produção

- **O que fica registado** em cada previsão (FR-07): `model_version`, `recorded_at`, `fetched_at`, `predicted_at`, ETA, risco e as três features que explicam os alertas (velocidade, atraso no segmento, rácio de headway). O worker regista o estado de cada ciclo (`servico_inferencia.md` §2).
- **O que não é medido em tempo real:** o erro das previsões. As passagens observadas só se conhecem depois, e o serviço não as compara com as previsões.
- **Proposta (fora do prazo):** um trabalho diário que junte as previsões gravadas às passagens observadas da base do serviço e calcule o MAE por linha e dia, a taxa de eventos contra o risco médio previsto, e o PSI das três features registadas face ao treino. É o mesmo cálculo do `drift.py`, sobre o serviço em vez do teste.

### 7.4 Mitigação

- **Treino final com a semana completa:** cada hora vista em dias úteis e fim de semana; `hour` e `day_type` passam a separar os períodos.
- **Medianas sem o dia da amostra (t11.2):** o modelo aprende a usar os atrasos atuais (`ahead_delay_s`, `segment_delay_s`) em vez de confiar nas medianas.
- **Limiares escolhidos na validação**, nunca no teste.
- **Próximos passos** (fora do prazo): retreino periódico com uma janela móvel, calibração por tipo de dia, e o registo contínuo da §7.3.

## 8. Limitações

- **Período curto:** uma semana, sem feriados nem tempo extremo; o início de dezembro pode não representar o resto do ano.
- **Verdade interpolada:** as passagens são interpoladas entre relatos com 49 s de intervalo mediano, não registos de chegada (`modelos.md` §3.6).
- **Atraso relativo às medianas,** sem horário por paragem (§3.3).
- **Desvios:** o matching usa só a topologia TfL mais recente; relatos de autocarros desviados ficam fora do percurso e não dão passagens (`cobertura_dados.md` §5).
- **Uma só chave BODS** e dois coletores durante a recolha de treino: 43% dos pedidos a menos de 5 s do anterior, sem nenhum 429 (`validacao.md` §4).
- **Arranque a frio no serviço:** sem histórico recente, faltam headways e atrasos da frente na primeira meia hora (`servico_inferencia.md` §8).
- **Drift não monitorizado em produção** (§7.3).
- **Meteorologia e eventos** fora do âmbito: não há features para eles.

## 9. Reprodutibilidade

Procedimento final (`cobertura_dados.md` §3), sempre sobre o snapshot e com `--no-match`:

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/coverage.py --snapshot C:\IACD_data\snapshots                                    # 14/12 00:00 UTC
python Demo/features.py --db <snapshot> --no-match --split-at <corte>                         # avaliação
python Demo/eta_model.py --dataset <eta_…>;  python Demo/risk_model.py --dataset <risk_…>
python Demo/features.py --db <snapshot> --no-match --test-frac 0                              # produção
python Demo/eta_model.py --dataset <eta_…> --from <eta de avaliação>.json                     # idem para o risco
python Demo/backtest.py --db <snapshot> --out-dir reports                                     # 15/12
python Demo/drift.py --out-dir reports
python Demo/coverage.py --db <snapshot> --out-dir reports
```

- **Artefactos:** o snapshot e o seu `.sha256` (guardados em `C:\IACD_data\snapshots\`, fora do Git pelo tamanho); datasets e históricos em `datasets/`; modelos em `models/`; os relatórios finais em `reports/`, no repositório.
- **Identificação:** o hash do snapshot aparece no relatório de cobertura; cada modelo grava o dataset, o histórico, as versões do código e das bibliotecas.
- **Bibliotecas:** scikit-learn 1.9.1 e joblib 1.6.0 fixadas em `requirements.txt` (um modelo gravado só abre com as mesmas versões).
- **Aleatoriedade:** `random_state=0` nos modelos e `--seed 0` no bootstrap.

## 10. Explicação para a defesa

- **Porque não usar o Countdown como verdade?** É uma previsão da TfL. A verdade são as passagens observadas no GPS; o Countdown é avaliado contra elas, como o nosso modelo.
- **Porque é que o "atraso" não é face ao horário?** O BODS não dá horário por paragem, e nas linhas de alta frequência a TfL gere intervalos, não horários. Medimos "mais lento do que o habitual" e dizemo-lo assim.
- **Como se evita a fuga de dados?** Divisão cronológica, amostras que atravessam o corte descartadas, medianas só do treino e sem o dia da própria amostra, e uma verificação em cada relato de que nenhuma informação é posterior a ele.
- **Porque é que o modelo perdia para o Countdown nos horizontes longos no primeiro ensaio?** A 07/12 treinou com domingo e testou numa tarde de dia útil (§7.2). A 09/12, com dois dias úteis no treino e as medianas t11.2, ganha em todos os horizontes (§6.1). A resposta final depende da semana completa.
- **Para que serve o modelo, se as medianas + à frente são tão boas?** No ensaio de 09/12 erra menos 23 s do que elas, mais nos horizontes longos. É a única forma de juntar posição, hora, regularidade e atrasos num só número. Se não ganhar no teste final, dizemo-lo: o backtest compara sempre com as regras.
- **Porque calibrar?** A API abre alertas por limiares de probabilidade; uma probabilidade de 0,5 deve querer dizer metade dos casos.
- **Porque gradient boosting e não uma rede neuronal ou um modelo de séries temporais?** Dados tabulares com valores em falta, uma semana de histórico e a necessidade de treinar em minutos e explicar por importância das features.
- **Porque 15 min e não 30?** É o limite inferior do pedido no Canvas. Com 15 min, um quarto das janelas já acaba no fim da rota (`modelos.md` §2.7); com 30, mais janelas ficariam cortadas e sairiam do rótulo. E o erro do ETA cresce depressa depois dos 15 min (§6.1).
- **O que acontece quando o comportamento muda?** O `drift.py` mostra-o por dia e entre treino e teste; em produção falta o registo contínuo do erro (§7.3).
- **O que faríamos a seguir?** Mais semanas de dados, retreino periódico, calibração por tipo de dia, monitorização do erro em produção e, se houver, um horário por paragem.

## 11. Números a atualizar

| Quando | Secção | Fonte | Estado |
| :--- | :--- | :--- | :--- |
| 09/12 | §6.4 e `modelos.md` §3.7: efeito da t11.2 | `features.py` com e sem `--in-sample-medians`, `eta_model.py`, `risk_model.py`, `backtest.py` | Feito (ensaio de 09/12) |
| 09/12 | §0, §2.3, §2.5, §6, §7.2: ensaio de 09/12 | `coverage.py`, `backtest.py` e `drift.py` sobre o snapshot de desenvolvimento | Feito |
| 15/12 | §0, §6.1–6.3 | `backtest_<carimbo>.md` final em `reports/` | Por fazer |
| 15/12 | §6.4 | Manter o ensaio de 09/12 (a comparação t11.1/t11.2 não se repete) | — |
| 15/12 | §7.2 | `drift_<carimbo>.md` final em `reports/`; o ensaio de 07/12 fica como exemplo | Por fazer |
| 15/12 | §2.2–2.5: volume, qualidade, lacunas, hash do snapshot, tamanho dos datasets | `coverage_<carimbo>.md` final; JSON dos modelos | Por fazer |
| 15/12 | §0 (latência) | `validation_<carimbo>.md` final (T20) | Por fazer |
| 15/12 | Estado no topo | — | Por fazer |
