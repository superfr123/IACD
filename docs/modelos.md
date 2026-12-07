# Modelos

Modelos treinados sobre o dataset de `Demo/features.py` (colunas e regras em `docs/dicionario_dados.md`). A secção 1 descreve o modelo de ETA (T12); a secção 2, o modelo de risco de atraso (T13).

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

- **Medianas dentro da amostra (principal).**
  - Nas amostras de treino, as medianas históricas incluem a própria viagem e as viagens à volta dela. Por isso, no treino, `hist_travel_s` parece mais exato do que é, e os atrasos dos outros autocarros (`ahead_delay_s`, `segment_delay_s`) parecem mais pequenos.
  - No serviço, as medianas vêm só do passado, e são esses atrasos que trazem informação nova.
  - Correção proposta: `features.py` versão t11.2, com medianas calculadas sem o dia da própria amostra (deixar um dia de fora). Precisa de pelo menos 3 dias de dados (09/12/2026).
  - A mesma correção afeta o rótulo do T13, que também mede atrasos em relação às medianas.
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

- **Medianas dentro da amostra (§1.9).** No treino, as medianas incluem a própria viagem, por isso os atrasos (e a taxa do evento) aparecem encolhidos. A correção prevista (t11.2, medianas sem o dia da amostra) muda também este rótulo.
- **Tipo de dia e hora.** O evento depende muito da hora e da linha. Só uma semana completa cobre cada hora em dias úteis e fim de semana.
- **Calibração com a validação.** A calibração assume que a taxa do evento na validação é a do período seguinte. Uma mudança de taxa (por exemplo, de dia útil para fim de semana) descalibra as probabilidades; a tabela de fiabilidade no teste mostra-o.
- **Limiares.** Os recomendados hoje (0,19 e 0,32) refletem estas poucas horas. Fixar os da API só depois do treino final.
