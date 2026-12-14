# Modelos

Modelos treinados sobre o dataset de `Demo/features.py` (colunas e regras em `docs/dicionario_dados.md`). A secção 1 descreve o modelo de ETA (T12); a secção 2, o modelo de risco de atraso (T13); a secção 3, o backtest dos dois (T18).

O resumo para a avaliação (dados, rótulos, resultados por linha, drift e limitações) está em `docs/relatorio_ml.md` (T22).

## 1. Modelo de ETA (T12)

Código: `Demo/eta_model.py`. Testes: `Demo/tests/test_eta_model.py`.

### 1.1 Como correr

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/features.py --db C:\IACD_data\bus_data.db                    # dataset com divisão treino/teste
python Demo/eta_model.py                                                 # dataset mais recente: escolhe, treina, avalia e grava
python Demo/eta_model.py --dataset C:\IACD_data\datasets\eta_<data>.csv.gz --no-save
```

- Sem `--dataset`, usa o `eta_*.csv.gz` mais recente de `IACD_DATA_DIR/datasets/`.
- `--preset` e `--target` (juntos) saltam a escolha da configuração (§1.4).
- `--no-importance` salta a importância por permutação; `--no-save` só imprime o relatório.
- `--select-max-rows` limita as linhas usadas para ajustar cada candidato (1 000 000 por omissão).

### 1.2 Previsões comparadas

Todas são comparadas com a passagem observada (`eta_s`), nas mesmas amostras de teste:

| Nome no relatório | Previsão |
| :--- | :--- |
| `median` | `hist_travel_s`: soma das medianas históricas dos segmentos até à paragem. Modelo de referência, sem aprendizagem |
| `+ahead` | `hist_travel_s + ahead_delay_s`: as medianas corrigidas pelo atraso atual dos outros autocarros nesses segmentos. Regra simples com informação em tempo real |
| `model` | o modelo de gradient boosting (§1.3) |
| `Countdown` | previsão da TfL (`countdown_eta_s`), só nas amostras em que existe e tem no máximo 300 s (§1.5) |

O modelo só vale a pena se for melhor do que as duas regras.

### 1.3 Modelo

- **Algoritmo:** `HistGradientBoostingRegressor` do scikit-learn.
  - Trata valores em falta (`NaN`) sem imputação e aceita `line_ref` e `direction` como categorias.
  - É da mesma família do LightGBM (árvores sobre histogramas). O scikit-learn já está instalado, por isso o LightGBM não justificava mais uma dependência.
- **Perda:** erro absoluto, porque a métrica principal é o MAE.
- **Features:** as 15 do dataset (13 numéricas + `line_ref` e `direction`).
  - As categorias ficam fixas no treino (linhas do dataset; `inbound` e `outbound`) e são gravadas com o modelo. Uma linha desconhecida no serviço passa a `NaN`.
  - Uma coluna sem nenhum valor no treino (por exemplo `departure_delay_s` antes de haver partidas observadas) não é usada, e fica registada em `unused_features`.
- **Alvo**, um de dois:
  - `direct`: o modelo prevê `eta_s`;
  - `residual`: o modelo prevê `eta_s − hist_travel_s` e soma-lhe `hist_travel_s`.
- **Previsões** limitadas a ≥ 0 s.

### 1.4 Escolha da configuração sem usar o teste

1. Os dados de treino são divididos outra vez no tempo, com a mesma regra da divisão treino/teste (`dicionario_dados.md` §3):
   - *V* = quantil 80% dos instantes de corte do treino;
   - validação: amostras com *t* ≥ *V*;
   - treino interno: amostras com `passed_at` < *V*;
   - as amostras entre os dois são descartadas.
2. Seis candidatos (2 alvos × 3 predefinições) são ajustados no treino interno e avaliados na validação:
   - `light`: árvores de 31 folhas, 300 iterações;
   - `medium`: profundidade 6, pelo menos 500 amostras por folha, regularização L2;
   - `strong`: profundidade 4, pelo menos 2 000 amostras por folha, 200 iterações.
3. O candidato com menor MAE de validação é ajustado de novo em todo o treino e avaliado uma única vez no teste.

### 1.5 Métricas e relatório

- **Métricas:**
  - **MAE** (principal) e RMSE;
  - mediana e percentil 90 do erro absoluto;
  - **viés** = média de (previsto − observado). Negativo = otimista (prevê a chegada mais cedo do que acontece).
- **Tabela de teste:** as métricas no total, por linha e por horizonte. O horizonte é o `eta_s` observado, em intervalos de 0–2, 2–5, 5–10, 10–15, 15–20 e 20–30 min.
- **Countdown:**
  - Só entram amostras com previsão do Countdown com no máximo 300 s, o mesmo limite de frescura da API (`LIVE_MAX_STALENESS_S`). O relatório indica a cobertura e a idade mediana.
  - As previsões do Countdown também são limitadas a ≥ 0 s.
  - A tabela compara as quatro previsões nessas amostras.
- **Treino / validação / teste:** o MAE de cada previsão nos três conjuntos. Serve para detetar sobreajuste e a fuga das medianas (§1.9).
- **Importância por permutação:** aumento do MAE quando os valores de uma feature são baralhados, em até 20 000 amostras de teste. No alvo `residual`, baralhar `hist_travel_s` também baralha a parte somada.

### 1.6 Artefacto

Grava em `IACD_DATA_DIR/models/` (fora do Git) dois ficheiros com o mesmo carimbo:

- **`eta_<carimbo>.joblib`:** o estimador, o alvo, os parâmetros, as categorias e a lista de features.
- **`eta_<carimbo>.json`:**
  - `model_version` (`eta-t12.1-<carimbo>`): o valor que o worker envia à API em cada previsão;
  - `role`: `evaluation` (treinado no treino de um dataset com teste) ou `deployment` (§1.7);
  - os dados de origem: `dataset_file` e `history_file` (o `history_<data>.json` do mesmo dataset), `features_version`, `split_at` e o período dos dados;
  - a configuração: alvo, predefinição, parâmetros e origem da escolha;
  - os resultados: a tabela de seleção, as métricas, a importância e as versões de Python, scikit-learn, joblib, numpy e pandas.

Um modelo gravado com joblib só abre com as mesmas versões do scikit-learn e do joblib. Por isso estão fixadas em `requirements.txt` (1.9.1 e 1.6.0), que é também a lista da imagem Docker do worker.

Uso no worker (T17, `Demo/worker.py`; descrito em `docs/servico_inferencia.md`):

```python
model, meta = eta_model.EtaModel.load(eta_path)      # o eta_ de produção mais recente
history = features.History.from_json(json.loads(
    (DATA_DIR / "models" / meta["history_file"]).read_text(encoding="utf-8")))
# linhas = report_features(...).values + target_features(...) para cada paragem à frente
eta_s = model.predict(pd.DataFrame(linhas))
```

### 1.7 Modelo de produção

O modelo de avaliação usa medianas calculadas só com o período de treino. O worker deve usar medianas com todos os dados. Por isso:

```powershell
python Demo/features.py --db C:\IACD_data\bus_data.db --test-frac 0
python Demo/eta_model.py --dataset C:\IACD_data\datasets\eta_<data>.csv.gz --from C:\IACD_data\models\eta_<carimbo da avaliação>.json
```

- O segundo comando ajusta a configuração escolhida na avaliação em todas as amostras e grava um modelo com `role = deployment`.
- Fica associado ao `history_<data>.json` desse export, que é o que o worker carrega.
- Não tem métricas de teste: os resultados a citar são os do modelo de avaliação.
- Nas duas exportações, as amostras de treino usam as medianas sem o seu dia de serviço (t11.2, §1.9). O `history_<data>.json` guardado tem todos os dias do treino, que é o que o worker usa.

### 1.8 Primeiros resultados (06/12/2026, não finais)

Dataset `eta_20261206T2159Z`: cerca de 4,5 h de domingo à tarde e noite (17:35–21:58 UTC). Estes números servem para validar o código; os resultados finais saem dos dados de uma semana (14/12/2026).

- **Amostras:** treino 80 369, teste 31 875 (a partir das 20:29:49).
- **Validação:** a partir das 19:45:08.
- **Tempos:** cada candidato demorou 1–24 s a ajustar.
- **Escolha:** `direct/strong` (MAE de validação 70,7 s, contra 76,8 s da mediana).

Teste (MAE / viés, em segundos):

| | Mediana | +ahead | Modelo |
| :--- | ---: | ---: | ---: |
| Todas as amostras | 121,1 / +11,7 | **111,0** / −2,6 | 126,6 / +31,8 |

Nas 30 268 amostras com previsão do Countdown (95,0%; idade mediana 24 s):

| | MAE |
| :--- | ---: |
| Countdown | 118,8 |
| Mediana | 118,8 |
| +ahead | **109,1** |
| Modelo | 127,0 |

- **Countdown:** quase sem viés até 10 min (no máximo 3,2 s em média), e cada vez mais otimista depois: −47 s a 15–20 min, −165 s a 20–30 min.

O modelo **ainda não bate as regras simples**. Dois motivos:

1. **Mudança de período.** O teste é o fim da noite de domingo, mais rápido do que o fim da tarde do treino, e o modelo sobrestima (+32 s). Com poucas horas de dados, `hour` e `day_type` não podem aprender estas diferenças.
2. **Medianas dentro da amostra (§1.9).** No treino, `+ahead` parece pior do que a mediana. No teste acontece o contrário, e é a melhor previsão. Por isso o modelo aprende a ignorar `ahead_delay_s`: a importância por permutação é ≈ 0, e quase toda a previsão vem de `hist_travel_s`.

| MAE (s) | Treino (na amostra) | Validação | Teste |
| :--- | ---: | ---: | ---: |
| Mediana | 86 | 77 | 121 |
| +ahead | 108 | 93 | 111 |

### 1.9 Limitações e próximos passos

- **Medianas dentro da amostra (corrigido na t11.2).**
  - Até à t11.2, as medianas das amostras de treino incluíam a própria viagem e as viagens à volta dela. Por isso, no treino, `hist_travel_s` parecia mais exato do que é, e os atrasos dos outros autocarros (`ahead_delay_s`, `segment_delay_s`) pareciam mais pequenos.
  - No serviço, as medianas vêm só do passado, e são esses atrasos que trazem informação nova.
  - Correção: `features.py` versão t11.2. Cada amostra de treino usa as medianas do período de treino sem o seu dia de serviço (04:00–04:00 de Londres); as amostras de teste e o worker continuam com as de todo o período de treino. Definição em `dicionario_dados.md` §5.
  - A mesma correção muda o rótulo do T13 nas amostras de treino (§2.8).
  - O efeito mede-se com os dados de 09/12/2026, comparando com `--in-sample-medians` (o comportamento da t11.1) nos mesmos dados.
- **Tipo de dia e hora.** Antes de uma semana completa, cada hora foi vista num só tipo de dia, e o período de teste pode ter horas que o treino não tem.
- **Divisão final.** Com a recolha de 06/12 a 13/12, um teste com os últimos 30% fica quase só com o fim de semana, que o treino mal conhece. A escolha de `--split-at` é feita a 14/12.
- **Tempo de treino.** Uma semana tem cerca de 5 milhões de amostras. Estimativa: 1–3 min por candidato, ajustado em 1 milhão de linhas; 10–15 min no total, incluindo o ajuste final.
- **Imagem Docker.** O scikit-learn e o scipy aumentam a imagem `iacd/demo` de 184 MB para 648 MB, tamanho indicado pelo Docker.

## 2. Modelo de risco de atraso (T13)

Código: `Demo/risk_model.py` (modelo) e `Demo/features.py` (amostras, features e rótulo). Testes: `Demo/tests/test_risk_model.py` e `Demo/tests/test_features.py`.

O modelo dá a probabilidade de atraso que o worker (T17) envia à API em `delay_risk`. A API abre um alerta para o autocarro quando passa de `ALERT_RISK_MEDIUM` (médio) ou `ALERT_RISK_HIGH` (alto), e mantém-no enquanto o risco se mantiver (`docs/servico_inferencia.md` §7).

### 2.1 Como correr

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/features.py --db C:\IACD_data\bus_data.db      # escreve também risk_<data>.csv.gz
python Demo/risk_model.py                                  # dataset de risco mais recente: escolhe, calibra, avalia e grava
python Demo/risk_model.py --dataset C:\IACD_data\datasets\risk_<data>.csv.gz --no-save
```

Opções iguais às do `eta_model.py` (§1.1), exceto `--target`, que não existe aqui.

### 2.2 Amostra e rótulo

- **Amostra:** um relato GPS de uma viagem, no instante de corte *t*, entre duas paragens do ramo. Uma por relato; não há paragem-alvo.
- **Rótulo** (contrato §7, definição 5): o atraso do próprio autocarro nos 15 min seguintes a *t* é superior a 120 s (`DELAY_EVENT_HORIZON_MIN`, `DELAY_EVENT_THRESHOLD_S`).
- **Como o atraso é medido:**
  - janela (*t*, *t* + 15 min];
  - `future_delay_s` = tempo decorrido na janela − mediana histórica do tempo para percorrer o mesmo troço. É a mesma conta do `hist_travel_s`: mesmas medianas, hora e tipo de dia de *t*, segmentos parciais nas duas pontas;
  - quando a janela começa e acaba em paragens, isto é a soma dos atrasos por segmento da definição 5. A diferença: um autocarro parado, que não passa nenhuma paragem, também conta como atraso.
- **Fim da rota.** O `arrivals.py` quase nunca regista a passagem na última paragem, porque o percurso acaba nela ou pouco antes. Regra:
  - se o último relato da viagem está a menos de 200 m da última paragem (`ROUTE_END_TOL_M`), a viagem chegou ao fim no primeiro relato a menos de 30 m dessa posição final;
  - se isso acontece dentro da janela, a janela acaba aí;
  - assim, o tempo parado no terminal no fim da viagem não conta como atraso.
- **Amostras descartadas** (contadas nas verificações do `features.py`):
  - o percurso acaba antes do fim da janela sem chegar ao fim da rota (viagem encurtada, autocarro perdido ou fim dos dados);
  - os relatos à volta do fim da janela estão a mais de 180 s um do outro (`ARRIVAL_MAX_GAP_S`, o mesmo limite das chegadas);
  - relatos depois do fim da rota.
- **Divisão:** o mesmo instante *S* do dataset de ETA. Treino = fim da janela antes de *S*; teste = *t* ≥ *S*; as que atravessam *S* são descartadas.
- O rótulo usa o futuro da viagem (é um rótulo). As features continuam a usar só o que é conhecido em *t*, e o `features.py` verifica isso em cada relato.
- **É um indicador aproximado (proxy):** mede o atraso face ao tempo habitual, não face a um horário, que o BODS não dá por paragem (contrato §7).

### 2.3 Features

14 features, calculadas por `features.risk_features` a partir do mesmo `report_features` do ETA:

- **Do relato:** `progress`, `hour`, `day_type`, `avg_speed_kmh`, `segment_delay_s`, `headway_s`, `headway_ratio`, `departure_delay_s`, `line_ref`, `direction` (definições em `dicionario_dados.md` §4).
- **Do troço que o autocarro deve percorrer em 15 min, pelas medianas:**
  - `window_median_s`: mínimo entre 900 s e a mediana do tempo até ao fim da rota;
  - `window_stops`: paragens nesse troço;
  - `ahead_delay_window_s` e `ahead_coverage_window`: atraso atual dos outros autocarros nesses segmentos e fração com observação (como `ahead_delay_s` e `ahead_coverage`).

### 2.4 Modelo, escolha e calibração

- **Algoritmo:** `HistGradientBoostingClassifier` (perda logarítmica), com as três predefinições do ETA (§1.4).
- **Escolha:** a mesma divisão interna do treino (§1.4), com o fim da janela no lugar de `passed_at`.
  - Cada predefinição é ajustada no treino interno.
  - Fica a que tem maior **ROC AUC** na validação. A perda logarítmica antes da calibração favoreceria um modelo tímido; a ordenação é o que a calibração não corrige.
- **Calibração:** regressão isotónica das probabilidades na validação.
  - O modelo final é o modelo do treino interno mais esta calibração. Não é reajustado com todo o treino, porque a calibração tem de vir de dados que o modelo não viu.
  - O modelo de produção segue o mesmo procedimento sobre um export `--test-frac 0`, com `--from` (§1.7).
- **Limiares recomendados**, escolhidos na validação e gravados no JSON (`recommended_thresholds`):
  - `ALERT_RISK_MEDIUM` = limiar com maior F1;
  - `ALERT_RISK_HIGH` = limiar com maior F0,5 (dá mais peso à precisão), nunca abaixo do médio.
  - Mudar os valores da API é parte do T16.

### 2.5 Métricas e relatório

- **Probabilidades:** perda logarítmica e Brier, comparadas com uma probabilidade constante igual à taxa do treino interno (Brier skill = 1 − Brier ÷ Brier da constante; negativo = pior do que a constante). Também a perda antes e depois da calibração.
- **Ordenação:** ROC AUC e precisão média (AP).
- **Fiabilidade:** em cada intervalo de 0,1 de probabilidade prevista, a média prevista e a taxa observada.
- **Alertas:** a 0,2 / 0,3 / 0,4 / 0,5 / 0,6 / 0,75 e nos limiares recomendados:
  - parte dos relatos sinalizada;
  - precisão, recall, taxa de falsos positivos e F1.
- **Regra de referência:** os motivos atuais da API usados como classificador: velocidade ≤ 8 km/h, ou atraso no segmento ≥ 60 s, ou rácio de headway ≥ 1,5.
- **Por linha;** perda logarítmica no treino interno, na validação (que é também a dos dados de calibração) e no teste.
- **Importância por permutação:** aumento da perda logarítmica.

### 2.6 Artefacto

- `risk_<carimbo>.joblib`: o classificador, a calibração, os parâmetros e as categorias.
- `risk_<carimbo>.json`:
  - `model_version` = `risk-t13.1-<carimbo>`;
  - `role`, `dataset_file`, `history_file`, `risk_version`;
  - a configuração, os limiares recomendados, as métricas e as versões.
- O worker carrega-o com `RiskModel.load` e chama `predict_proba` em linhas de `features.risk_features`.
- **Os dois modelos de produção (ETA e risco) devem vir do mesmo export `--test-frac 0`,** para usarem o mesmo `history_<data>.json`. O worker só usa um par de modelos de produção com o mesmo histórico (`docs/servico_inferencia.md` §4).

### 2.7 Primeiros resultados (06/12/2026, não finais)

Dataset `risk_20261206T2259Z`: cerca de 5,4 h de domingo à tarde e noite (17:35–22:58 UTC).

- **Amostras:** treino 6 277 (treino interno 4 599, validação 1 256 a partir das 20:04:49), teste 2 453 a partir das 21:07:35.
- **Descartadas:** 1 429 por o percurso acabar antes da janela, 484 por intervalo entre relatos, 231 depois do fim da rota, 330 na divisão. Um quarto das janelas acaba no fim da rota.
- **Taxa do evento:** treino 24,8%, teste 17,9%. Muda muito por linha entre o fim da tarde e a noite:

| Linha | Treino | Teste |
| :--- | ---: | ---: |
| 38 | 42% | 9% |
| 73 | 18% | 31% |
| 158 | 24% | 3% |

- **Escolha:** `medium` (ROC AUC de validação 0,671; `light` 0,665; `strong` 0,599).

No teste, **o modelo ainda não generaliza**:

- **Probabilidades:** perda logarítmica 0,672, contra 0,482 da probabilidade constante. Brier 0,181, contra 0,151 (skill −20%).
- **Ordenação:** ROC AUC 0,44; AP 0,16, abaixo da taxa de 17,9%.
- **Alertas:**

| Regra | Sinalizados | Precisão | Recall |
| :--- | ---: | ---: | ---: |
| Regra dos motivos da API | 40% | 21% | 47% |
| Limiar médio recomendado (0,19) | 64% | 14% | 52% |
| Limiar 0,5 | 7,5% | 14% | 6% |

Com 4 600 relatos de treino de uma única tarde, o modelo aprende diferenças entre linhas e troços dessa tarde que mudam à noite. A importância por permutação não é estável.

O código fica pronto; os resultados a apresentar saem de uma semana de dados (14/12/2026).

### 2.8 Limitações e próximos passos

- **Medianas dentro da amostra (corrigido na t11.2, §1.9).** Até à t11.2, as medianas do treino incluíam a própria viagem, por isso os atrasos (e a taxa do evento) apareciam encolhidos. Agora o rótulo `future_delay_s` de uma amostra de treino mede-se face às medianas sem o seu dia de serviço, como as features.
- **Tipo de dia e hora.** O evento depende muito da hora e da linha. Só uma semana completa cobre cada hora em dias úteis e fim de semana.
- **Calibração com a validação.** A calibração assume que a taxa do evento na validação é a do período seguinte. Uma mudança de taxa (por exemplo, de dia útil para fim de semana) descalibra as probabilidades; a tabela de fiabilidade no teste mostra-o.
- **Limiares.** Os recomendados hoje (0,19 e 0,32) refletem estas poucas horas. Fixar os da API só depois do treino final. Fixados a 14/12 em 0,27 / 0,46 (§3.8).

## 3. Backtest (T18)

Código: `Demo/backtest.py`. Testes: `Demo/tests/test_backtest.py`.

O backtest avalia os **modelos de avaliação já gravados** no teste dos datasets em que foram treinados, sem os reajustar. A execução final (14/12/2026) correu o mesmo script sobre os modelos finais (§3.8).

### 3.1 Como correr

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/backtest.py                                   # modelos de avaliação mais recentes
python Demo/backtest.py --eta-model C:\IACD_data\models\eta_<carimbo>.json --risk-model C:\IACD_data\models\risk_<carimbo>.json
python Demo/backtest.py --out-dir reports                 # execução final, que fica no repositório
```

- Sem `--eta-model` / `--risk-model`, usa os JSON mais recentes com `role` `evaluation`. Um modelo de produção é recusado, porque não tem teste.
- `--db` (por omissão a base de dados do `contract.py`, só leitura) dá a hora a que cada relato chegou pela primeira vez. `--no-db` dispensa-a: todos os relatos contam como recebidos a tempo.
- `--medium`, `--high`, `--clear-margin`, `--expire-s`: os limiares da API (por omissão os do `Api_service/app/config.py`: 0,50, 0,75, 0,05 e 300 s). `--staleness-s` (300 s): idade máxima de um relato que o worker prevê.
- `--bootstrap` (1 000) e `--seed`: reamostragens do intervalo de confiança.
- Escreve `backtest_<carimbo>.md` (em português) e `backtest_<carimbo>.json` em `IACD_DATA_DIR/reports/`, ou em `--out-dir`. `--no-save` só imprime.
- **Avisos** no relatório:
  - os modelos de ETA e de risco vêm de exportações diferentes;
  - a versão das features mudou;
  - as métricas de teste recalculadas não batem com as do JSON do modelo (código, features ou bibliotecas mudaram).

### 3.2 O que acrescenta aos relatórios do T12 e do T13

Os relatórios de treino já comparam o modelo, as medianas, as medianas + à frente e o Countdown nas mesmas amostras, por linha e horizonte, e dão a precisão e o recall do risco por relato. O backtest acrescenta:

- **Cobertura:** que parte das amostras cada previsão consegue servir.
- **Incerteza:** intervalos de confiança das diferenças de MAE.
- **Hora e tipo de dia.**
- **Alertas:** o ciclo de vida da API repetido sobre o teste, com recall de episódios, alertas falsos por hora e antecedência.

### 3.3 ETA

- **Servido a tempo:** o worker só prevê relatos com até 300 s (`LIVE_MAX_STALENESS_S`). A hora de chegada de um relato é a do primeiro `fetched_at` com o mesmo `vehicle_ref` e `recorded_at`; o BODS repete cada relato em vários pedidos seguintes.
- **Cobertura** por linha e horizonte:
  - modelo e medianas: relato servido a tempo;
  - Countdown com qualquer idade e com até 300 s;
  - **subconjunto comum:** as três previsões ao mesmo tempo, para o mesmo veículo, paragem e instante de corte.
- **Erro:** MAE, RMSE, viés e erro absoluto p90 no subconjunto comum, e de cada previsão na sua própria cobertura.
- **Bootstrap por viagem:** as amostras de uma viagem estão correlacionadas, por isso reamostram-se viagens inteiras. Dá-se o intervalo de 95% (percentis) de MAE(modelo) − MAE(Countdown) e de MAE(modelo) − MAE(medianas + à frente), em geral e por horizonte.
- **Por tipo de dia e hora** de Londres, no subconjunto comum.

### 3.4 Risco e alertas

- **Por relato:** as métricas do T13 (perda logarítmica, Brier, ROC AUC) e a precisão, o recall e a FPR do modelo nos limiares da API e no recomendado, e da regra dos motivos da API.
- **Repetição dos alertas.** O ciclo de vida da API (`docs/servico_inferencia.md` §7) é repetido por autocarro, nos relatos servidos a tempo, pela ordem a que chegaram:
  - risco ≥ médio abre ou atualiza o alerta;
  - abaixo de médio − margem, fecha-o;
  - entre os dois, mantém-no e atualiza-o;
  - o worker volta a enviar um relato a cada ciclo até ele ter 300 s, por isso o alerta expira 300 s depois do mais cedo de dois momentos: o relato seguinte ou esse limite.
- **Episódio de atraso:** relatos seguidos da mesma viagem com `delay_event` = 1. Um intervalo de mais de 300 s entre relatos acaba o episódio. O **início** é o primeiro relato + `delay_onset_s`: quando o atraso passou mesmo de 120 s (`dicionario_dados.md` §8).
- **Um alerta avisa um episódio** se for do mesmo autocarro e estiver aberto entre 15 min antes do início e o fim do episódio.
  - **Recall:** episódios avisados; *antecipado* se o primeiro alerta abriu até ao início.
  - **Antecedência:** início − abertura do primeiro alerta, no máximo 15 min (o horizonte do modelo). Negativa = aviso tardio.
  - **Precisão dos alertas:** alertas que avisam pelo menos um episódio. **Falsos por hora:** os outros, por hora de autocarro (soma da duração das viagens do teste).
- **Por relato em alerta:** o autocarro tem um alerta aberto depois do relato, contra o evento desse relato: precisão, recall e FPR.
  - Com eventos frequentes, a precisão por episódio e o recall não distinguem um modelo seletivo de um alerta sempre aberto. Estas métricas distinguem.
  - Por isso o relatório inclui a referência **"Sempre em alerta"**.
- **Fontes repetidas:** o modelo no limiar da API e no recomendado, a regra dos motivos da API e a referência. Há também um varrimento do limiar médio de 0,10 a 0,90, **só para informação**: os limiares escolhem-se na validação, nunca no teste.

### 3.5 Primeiros resultados (07/12/2026, não finais)

Dados de 06/12 17:35 a 07/12 15:48 UTC. Teste a partir de segunda-feira 07/12 11:38 UTC (cerca de 4 h de dia útil): 153 553 amostras de ETA em 295 viagens e 10 954 relatos de risco. Modelos `eta_20261207T155232Z` (direct/light) e `risk_20261207T155239Z` (light), treinados sobretudo com domingo à tarde e noite.

**Chegada dos relatos.** Cada relato chega pela primeira vez 27 s depois do `recorded_at` em mediana (p90 39 s, máximo 124 s), por isso 100% dos relatos de teste seriam servidos a tempo. As linhas com mais de 5 min de atraso na tabela (20–35%) são repetições de relatos antigos, não relatos novos atrasados.

**ETA.**
- **Cobertura:** o Countdown tem previsão para 98,0% das amostras e com até 300 s para 95,3%. A cobertura é mais baixa na linha 73 (92,2%) e entre 20 e 30 min (91,7%).
- **Subconjunto comum (146 310 amostras),** MAE: modelo 141 s, medianas + à frente 117 s, Countdown 118 s, medianas 187 s.
- **Modelo − Countdown por horizonte** (intervalo de 95%):

| Horizonte | ΔMAE | IC 95% |
| :--- | ---: | ---: |
| 0–2 min | −11,7 s | [−12,6; −10,8] |
| 2–5 min | −7,7 s | [−9,5; −5,9] |
| 5–10 min | +1,9 s | [−1,6; 5,5] |
| 10–15 min | +9,2 s | [2,3; 16,2] |
| 15–20 min | +33,8 s | [22,7; 43,4] |
| 20–30 min | +79,0 s | [64,6; 94,9] |
| Todos | +23,1 s | [16,0; 29,9] |

- **Leitura:** o modelo é melhor até 5 min, empata até 10 min e é pior depois. O viés é −128 s: subestima, porque as medianas e o treino vêm de domingo e o teste é um dia útil. Por hora: às 11 h o modelo tem 90 s contra 117 s do Countdown; às 15 h, 197 s contra 144 s.

**Risco.**
- **Taxa do evento:** 69,7% no teste, contra 24% no treino. Pelo mesmo motivo, as medianas de domingo tornam quase todos os relatos de dia útil "atrasados".
- **Por relato:** ROC AUC 0,70 (o modelo ordena bem), mas a perda logarítmica (1,113) é pior do que a da taxa constante (1,081): as probabilidades estão calibradas para 24%.
- **Alertas** (621 episódios em 171 horas de autocarro):

| Fonte | Recall | Antecedência mediana | Precisão por relato | FPR por relato | Falsos / hora |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Modelo, limiar da API (0,50) | 18% | 440 s | 94% | 1% | 0,05 |
| Modelo, limiar recomendado (0,20) | 86% | 900 s (máximo) | 79% | 40% | 0,08 |
| Regra dos motivos da API | 94% | 900 s | 71% | 65% | 0,46 |
| Sempre em alerta | 100% | 900 s | 70% | 100% | 0,04 |

- **Leitura:** no limiar recomendado, o modelo avisa 86% dos episódios, a maior parte com o máximo de 15 min de antecedência, e tem menos de dois terços dos alertas falsos por relato da regra da API (FPR 40% contra 65%). No limiar 0,50 da API quase não há alertas.

Estes números servem para validar o código. Os resultados a apresentar saem dos modelos treinados com a semana inteira (14/12/2026) e da correção t11.2 das medianas. O ensaio de 09/12, já com a t11.2 e dois dias úteis no treino, está na §3.7.

### 3.6 Limitações

- **Verdade observada.** As passagens são interpoladas entre relatos GPS (T07), não registos de chegada.
- **Rótulo de risco.** O evento é um proxy (atraso face às medianas, não face a um horário). Muda com as medianas: desde a t11.2, no treino mede-se face às medianas sem o dia da amostra.
- **Relatos sem rótulo.** Janelas cortadas ou com falhas ficam fora do rótulo e da repetição dos alertas.
- **Repetição dos alertas.** Usa a hora da primeira chegada de cada relato e ignora o ciclo do worker (10 s).
- **Exposição.** As horas de autocarro somam a duração das viagens; o tempo no terminal entre viagens não conta.
- **Período.** Uma semana completa cobre cada hora em dias úteis e fim de semana; com um só dia útil, a deriva domingo → dia útil domina os resultados.

### 3.7 Efeito das medianas sem o dia da amostra (t11.2): ensaio de 09/12/2026 (não final)

**Montagem.** Os mesmos dados, a mesma divisão e o mesmo código; só muda a opção `--in-sample-medians` do `features.py` (comportamento t11.1, só para esta comparação).

- **Dados:** snapshot de desenvolvimento `bus_data_20261209T180727Z.db` (06/12 17:35 a 09/12 18:06 UTC; sem dados de 09/12 04:58 a 13:00, reinício do PC).
- **Teste:** a partir de terça-feira 08/12 16:00 UTC: 473 860 amostras de ETA em 896 viagens e 33 181 relatos de risco, só dias úteis à tarde e à noite.
- **O teste é igual nos dois casos:** as amostras de teste usam sempre as medianas de todo o treino. Muda o treino: com a t11.1, cada amostra de treino vê medianas que incluem a sua própria viagem.

| | t11.1 (medianas com o próprio dia) | t11.2 (medianas sem o próprio dia) |
| :--- | ---: | ---: |
| Datasets | `*_20261209T1812Z` | `*_20261209T1810Z` |
| Modelos | `eta_20261209T181709Z`, `risk_20261209T181718Z` | `eta_20261209T181459Z`, `risk_20261209T181516Z` |
| Configuração escolhida (ETA; risco) | residual/medium; strong | residual/medium; strong |
| **ETA:** MAE na validação → teste | 80,5 → 101,1 s | 92,0 → 92,6 s |
| ETA: viés no teste | −31,6 s | −12,2 s |
| ETA: MAE no subconjunto comum (Countdown 119,2 s) | 100,7 s | 92,2 s |
| ETA: modelo − Countdown (IC 95%) | −18,5 s [−22,4; −14,6] | −27,0 s [−30,6; −23,3] |
| ETA: MAE a 20–30 min (Countdown 194,8 s) | 170,8 s | 145,4 s |
| **Risco:** taxa de eventos no treino / teste | 24,1% / 34,0% | 30,6% / 34,0% |
| Risco: ROC AUC no teste | 0,703 | 0,749 |
| Risco: perda logarítmica (taxa constante) | 0,618 (0,668) | 0,567 (0,644) |
| Risco: Brier, ganho sobre a taxa constante | 10,3% | 17,4% |
| Risco: probabilidade média / eventos, 08/12 e 09/12 | 20,9% / 32,8%; 27,3% / 35,6% | 33,0% / 32,8%; 36,3% / 35,6% |
| Limiares recomendados (médio; alto) | 0,24; 0,36 | 0,26; 0,39 |
| Alertas no limiar 0,50 da API: recall, falsos / hora, FPR por relato | 31%, 0,22, 3% | 68%, 0,57, 15% |
| Alertas no limiar recomendado: recall, falsos / hora, FPR por relato | 93%, 0,47, 50% | 97%, 0,40, 65% |

Relatórios: `backtest_20261209T181827Z` e `drift_20261209T181838Z` (t11.1); `backtest_20261209T181803Z` e `drift_20261209T181814Z` (t11.2), em `C:\IACD_data\reports`.

**Leitura.**
- **A validação volta a prever o teste.** Com a t11.1, a validação prometia 80,5 s e o teste deu 101,1 s. Com a t11.2, 92,0 s e 92,6 s. As medianas da própria viagem tornavam o treino e a validação demasiado fáceis.
- **O modelo deixa de copiar as medianas.** Importância por permutação de `hist_travel_s`: 446 s com t11.1 e 399 s com t11.2. A de `ahead_delay_s` sobe de 2,7 s para 20,6 s, e `dist_to_stop_m` de 0,2 s para 15,6 s. O ganho é maior nos horizontes longos (20–30 min: 171 → 145 s), onde as medianas mais erram.
- **O risco fica calibrado.** Com a t11.1, os eventos no treino pareciam raros (24%) e o modelo previa 21–27% quando aconteciam 33–36%. Com a t11.2, a probabilidade média fica a menos de 1 ponto da taxa observada em cada dia de teste. O limiar 0,50 da API passa a abrir alertas úteis.
- **Alertas no limiar recomendado.** Com a t11.2, o limiar de F1 (0,26) é baixo: avisa 97% dos episódios, mas deixa os autocarros em alerta em 74% dos relatos (FPR 65%, acima dos 56% da regra da API). O limiar 0,50 é um ponto mais equilibrado: 68% de recall, 0,57 alertas falsos por hora e FPR 15%, contra 90%, 1,35 e 56% da regra da API. A escolha final dos limiares é feita a 14/12 (T16).
- **Decisão:** fica a t11.2, que já é o comportamento por omissão; `--in-sample-medians` serve só para repetir esta comparação.

**Limites deste ensaio.** O teste tem só tardes e noites de dias úteis (a manhã de 09/12 perdeu-se) e o treino tem só uma tarde de domingo. Os números finais da semana completa estão na §3.8.

### 3.8 Resultados finais (14/12/2026)

Sobre o snapshot congelado (`bus_data_20261214T001755Z.db`), corte a 11/12 03:00 UTC: treino de 06/12 a 10/12 (quatro dias úteis com falhas e um domingo à tarde), teste de sexta 11/12 até 14/12 00:13 (sexta, sábado e domingo).

```powershell
python Demo/backtest.py --db C:\IACD_data\snapshots\bus_data_20261214T001755Z.db --eta-model C:\IACD_data\models\eta_20261214T122452Z.json --risk-model C:\IACD_data\models\risk_20261214T122503Z.json --medium 0.27 --high 0.46 --out-dir reports
```

Relatório: `reports/backtest_20261214T220555Z.md` (1 min). Modelos de avaliação `eta_20261214T122452Z` (direct/light, MAE de validação 87,9 s) e `risk_20261214T122503Z` (medium, isotónico).

- **ETA** (1 523 616 amostras com Countdown recente): modelo 102,8 s, Countdown 110,9 s, medianas + à frente 109,5 s, medianas 134,8 s. Modelo − Countdown −8,1 s [−10,2; −5,8]; ganha em todos os horizontes menos 15–20 min (+0,5 s [−3,3; +4,4], empate). Por linha: 38 100,7 / 107,1 s, 73 95,7 / 112,7 s, 158 111,1 / 111,5 s. Ao fim de semana de madrugada e de manhã, as regras e o Countdown ganham-lhe: o treino não tem fim de semana de dia.
- **Risco:** taxa 27,1%, ROC AUC 0,798, precisão média 0,578, perda logarítmica 0,484 (constante 0,585). Subestima entre 0,2 e 0,7 (0,42 previsto para 0,61 observado).
- **Alertas no limiar 0,27:** recall 85% dos 3 603 episódios, antecedência mediana 828 s, 0,85 alertas falsos por hora de autocarro, FPR por relato 24%; regra dos motivos da API 91%, 900 s, 1,88 e 51%.
- **Limiares da API:** 0,27 / 0,46, os recomendados pelo modelo de produção `risk_20261214T124242Z` (validação 12–13/12, ROC AUC 0,784); a avaliação recomendou 0,27 / 0,38. Com 0,50 / 0,75 quase não haveria alertas (6% e 0,4% dos relatos).
- **Produção:** `eta_20261214T124220Z` e `risk_20261214T124242Z` (`--test-frac 0`, todos os dados, histórico `history_20261214T1233Z.json`), em serviço na VM desde 14/12.

Leitura, drift por dia e limitações: `docs/relatorio_ml.md` §6–§8.
