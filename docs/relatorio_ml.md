# Relatório de ML e dados (T22)

> **Estado a 08/12/2026.** O texto está completo; os números são do **ensaio de 07/12/2026** (dados de 06/12 17:35 a 07/12 15:48 UTC, teste na segunda-feira à tarde) e **não são finais**. Os finais saem dos modelos treinados a 14/12 sobre o snapshot congelado e dos relatórios de 15/12. A lista do que muda está na §11.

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

| Pergunta | Ensaio 07/12 (não final) | Onde |
| :--- | :--- | :--- |
| O ETA do modelo bate o Countdown da TfL? | Até 5 min sim (−12 a −8 s de MAE), empata entre 5 e 10 min, perde depois. No total, MAE 141 s contra 118 s (diferença +23 s, IC 95% [16; 30]) | §6.1 |
| E as regras simples? | Medianas + atraso dos autocarros da frente: 117 s, ao nível do Countdown. Só medianas: 187 s | §6.1 |
| O risco de atraso ordena bem os autocarros? | ROC AUC 0,70, mas as probabilidades ficaram calibradas para domingo (24% de eventos) num teste de dia útil (70%) | §6.2 |
| Os alertas avisam a tempo? | No limiar recomendado (0,20): 86% dos episódios avisados, antecedência mediana de 15 min (o máximo), 0,08 alertas falsos por hora de autocarro, FPR por relato 40% (regra atual da API: 65%) | §6.3 |
| Há drift? | Sim, forte, de domingo para a tarde de segunda: as medianas subestimam 182 s em média e a taxa de eventos passa de 21% para 70% | §7 |
| O serviço responde a tempo? | Do pedido ao BODS à previsão gravada: p95 8,1 s; 99,5% dos relatos em ≤ 30 s (NFR-01) | `validacao.md` §7.1 |

**Leitura.** Com um dia e meio de dados, o modelo de ETA já ganha ao Countdown nos horizontes curtos, mas a mudança de domingo para dia útil domina os horizontes longos e o risco. A semana completa (cada hora em dias úteis e fim de semana) e as medianas sem o dia da amostra (t11.2) atacam precisamente isso; os números finais dizem se chegou.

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
| Relatos SIRI-VM a cada ~30 s (Canvas H, ASM-01) | Intervalo entre relatos do mesmo autocarro | 49 s em mediana, p90 77 s (§2.3) |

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

### 2.3 Qualidade medida (ensaio de 07/12, 29,6 h; `cobertura_dados.md` §4)

- **Volume:** 72 450 relatos distintos (o BODS repete cada um 3,5 vezes em média), 2 169 viagens, 1,24 milhões de previsões Countdown.
- **Tempo:**
  - intervalo entre relatos do mesmo autocarro: 49 s em mediana, p90 77 s, 2,6% acima de 180 s;
  - primeira receção 27 s depois da hora GPS em mediana (p99 51 s): todos os relatos chegam a tempo de ser previstos (limite de 300 s).
- **Matching:** 100% dos relatos; fora do percurso 6,2%, sobretudo nas linhas 38 (10,6%) e 73 (8,2%), por desvios que as disrupções da TfL confirmam.
- **Passagens:** 93,4% das paragens percorridas têm passagem; 96,6% das passagens têm uma previsão Countdown com até 300 s para comparar.
- **Lacunas:** uma de 5,9 min (corte de energia a 07/12 20:15); silêncio noturno das linhas 38 e 73 (cerca de 01:45–04:45).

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

- **ETA:** uma amostra por (relato GPS, paragem à frente com passagem observada até 30 min depois), cerca de 10 por relato. Ensaio: 575 235 amostras.
- **Risco:** uma amostra por relato. Ensaio: 37 059 relatos.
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
2. **O habitual são as medianas do treino.** O rótulo muda com elas: uma tarde de dia útil medida contra medianas de domingo é quase toda "atrasada" (70% de eventos no ensaio, §7). A semana completa e a t11.2 reduzem este efeito, mas o rótulo continua relativo ao período de treino.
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
- **Medianas sem o dia da amostra (t11.2).** Até à t11.1, as medianas de uma amostra de treino incluíam a própria viagem. Por isso o treino parecia mais fácil do que o serviço: no ensaio de 08/12, o MAE de `hist_travel_s` nas amostras de treino era 93 s com as medianas da própria amostra e 205 s sem o seu dia. Os 205 s exageram, porque com só domingo e segunda cada dia é medido contra o outro tipo de dia; o das medianas + à frente ficou em 113 s nos dois casos. Agora cada amostra de treino usa as medianas sem o seu dia de serviço, como um relato em tempo real (`dicionario_dados.md` §5). O efeito nos modelos mede-se a 09/12 (`modelos.md` §3.7).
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

## 6. Resultados (ensaio 07/12, não finais)

Teste: segunda-feira 07/12 a partir das 11:38 UTC, cerca de 4 h; 153 553 amostras de ETA em 295 viagens, 10 954 relatos de risco. Modelos treinados sobretudo com domingo à tarde e noite, medianas t11.1. Relatório: `backtest_20261207T160309Z` (`modelos.md` §3.5).

### 6.1 ETA

Subconjunto comum (146 310 amostras: modelo, regras e Countdown com até 300 s ao mesmo tempo), MAE em segundos:

| Grupo | Modelo | Medianas + à frente | Medianas | Countdown | Viés do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Todas | 141 | **117** | 187 | 118 | −128 |
| Linha 38 | 172 | 129 | 233 | **119** | −162 |
| Linha 73 | 151 | **124** | 187 | 145 | −137 |
| Linha 158 | 123 | 108 | 171 | **100** | −109 |
| 0–2 min | **17** | 24 | 17 | 29 | −5 |
| 2–5 min | **45** | 52 | 49 | 53 | −29 |
| 5–10 min | 86 | 85 | 105 | **84** | −70 |
| 10–15 min | 137 | **121** | 180 | 127 | −122 |
| 15–20 min | 188 | **154** | 258 | 155 | −175 |
| 20–30 min | 271 | 195 | 372 | **192** | −263 |

- **Modelo − Countdown** (IC 95%, bootstrap por viagem): −11,7 s [−12,6; −10,8] a 0–2 min; −7,7 s [−9,5; −5,9] a 2–5 min; +1,9 s [−1,6; 5,5] a 5–10 min; +23,1 s [16,0; 29,9] no total.
- **Por linha:** a 73 é a mais difícil para todos (desvio em Albion Road desde 07/12 12:27, §2.3), e é aí que o Countdown mais perde (145 s).
- **Viés:** todas as previsões subestimam a tarde de dia útil; o modelo mais (−128 s), porque aprendeu com domingo. Por hora, o modelo ganha às 11 h (90 s contra 117 s do Countdown) e perde às 15 h (197 s contra 144 s).

### 6.2 Risco por relato

- Taxa do evento no teste 69,7% (24% no treino).
- ROC AUC 0,698 e precisão média 0,815: o modelo ordena bem.
- Perda logarítmica 1,113, pior do que a da probabilidade constante (1,081): a calibração ficou na taxa de domingo.
- No limiar recomendado (0,20): 46% dos relatos sinalizados, precisão 80%, recall 53%, FPR 30%. Regra dos motivos da API: precisão 71%, recall 71%, FPR 65%.

### 6.3 Alertas

O ciclo de vida dos alertas da API repetido por autocarro sobre o teste (`modelos.md` §3.4): 621 episódios de atraso em 171 horas de autocarro.

| Fonte | Recall | Antecedência mediana | Falsos / hora | Precisão por relato | FPR por relato |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Modelo, limiar da API (0,50) | 18% | 440 s | 0,05 | 94% | 1% |
| Modelo, limiar recomendado (0,20) | 86% | 900 s | 0,08 | 79% | 40% |
| Regra dos motivos da API | 94% | 900 s | 0,46 | 71% | 65% |
| Sempre em alerta (referência) | 100% | 900 s | 0,04 | 70% | 100% |

- Por linha, no limiar recomendado: recall 99% na 38, 73% na 73 e 93% na 158.
- Com 70% de eventos, "sempre em alerta" tem boa precisão por episódio; só a FPR por relato separa um modelo seletivo dele. Aí o modelo (40%) fica bem abaixo da regra da API (65%).
- O limiar 0,50 da API quase não abre alertas com probabilidades calibradas para 24%. Os limiares da API fixam-se depois do treino final (T16).

### 6.4 Efeito da correção das medianas (t11.2)

Comparação dos modelos treinados com e sem `--in-sample-medians` nos mesmos dados: `modelos.md` §3.7 (09/12/2026).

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

### 7.2 Ensaio de 07/12 (não final)

Modelos `eta_20261207T155232Z` e `risk_20261207T155239Z` (medianas t11.1).

| Dia, parte | Amostras ETA | MAE medianas | Viés medianas | MAE med. + à frente | MAE modelo | Eventos | Prob. média do modelo |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 06/12 (dom), treino | 196 559 | 89 | −21 | 106 | — | 21,2% | — |
| 07/12 (seg), treino | 225 123 | 95 | −47 | 114 | — | 26,4% | — |
| 07/12 (seg), teste | 153 553 | 188 | −182 | 118 | 141 | 69,7% | 24,7% |

- **Mudança de período, não só de dia.** A segunda de manhã (treino) é pouco mais lenta do que domingo. A tarde (teste) é muito mais: as medianas subestimam 182 s em média e a taxa de eventos triplica. A linha 38 passa de 40% de eventos de manhã para 86% à tarde.
- **As medianas + à frente aguentam** (106 → 118 s): o atraso atual dos autocarros da frente corrige quase todo o viés. Por isso são a regra a bater.
- **Treino → teste, features do ETA com PSI ≥ 0,25:** `hour` e `day_type` (pela própria divisão: o teste é só tarde de dia útil), `segment_delay_s`, `ahead_delay_s` e `headway_ratio`. Os atrasos medidos face às medianas são os que mais mudam: as medianas são de domingo.
- **Rótulos:** `future_delay_s` mediano 32 → 188 s e eventos 24% → 70% (PSI 1,37 e 0,91). `eta_s` fica estável (PSI 0,002): a distância às paragens não muda, só a velocidade.
- **Efeito no risco:** o modelo ordena bem (ROC AUC 0,70), mas prevê 25% em média quando acontecem 70%. É deriva da taxa (*prior shift*), que a calibração na validação não pode antecipar.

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
- **Porque é que o modelo perde para o Countdown nos horizontes longos?** No ensaio, treinou com domingo e testou numa tarde de dia útil (§7.2). A resposta final depende da semana completa.
- **Para que serve o modelo, se as medianas + à frente são tão boas?** Ganha nos horizontes curtos e é a única forma de juntar posição, hora, regularidade e atrasos num só número. Se não ganhar no teste final, dizemo-lo: o backtest compara sempre com as regras.
- **Porque calibrar?** A API abre alertas por limiares de probabilidade; uma probabilidade de 0,5 deve querer dizer metade dos casos.
- **Porque gradient boosting e não uma rede neuronal ou um modelo de séries temporais?** Dados tabulares com valores em falta, uma semana de histórico e a necessidade de treinar em minutos e explicar por importância das features.
- **Porque 15 min e não 30?** É o limite inferior do pedido no Canvas. Com 15 min, um quarto das janelas já acaba no fim da rota (`modelos.md` §2.7); com 30, mais janelas ficariam cortadas e sairiam do rótulo. E o erro do ETA cresce depressa depois dos 15 min (§6.1).
- **O que acontece quando o comportamento muda?** O `drift.py` mostra-o por dia e entre treino e teste; em produção falta o registo contínuo do erro (§7.3).
- **O que faríamos a seguir?** Mais semanas de dados, retreino periódico, calibração por tipo de dia, monitorização do erro em produção e, se houver, um horário por paragem.

## 11. Números a atualizar

| Quando | Secção | Fonte |
| :--- | :--- | :--- |
| 09/12 | §6.4 e `modelos.md` §3.7: efeito da t11.2 | `features.py` com e sem `--in-sample-medians`, `eta_model.py`, `risk_model.py`, `backtest.py` |
| 09/12 | §7.2: drift com medianas t11.2 | `drift.py` sobre os modelos do ensaio de 09/12 |
| 15/12 | §0, §6.1–6.3 | `backtest_<carimbo>.md` final em `reports/` |
| 15/12 | §7.2 | `drift_<carimbo>.md` final em `reports/` |
| 15/12 | §2.2–2.5: volume, qualidade, hash do snapshot, tamanho dos datasets | `coverage_<carimbo>.md` final; JSON dos modelos |
| 15/12 | §0 (latência) | `validation_<carimbo>.md` final (T20) |
| 15/12 | Estado no topo | — |
