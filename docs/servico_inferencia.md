# Serviço de inferência e alertas (T17, T16)

Como as previsões chegam ao dashboard: o worker (`Demo/worker.py`, T17) lê os relatos GPS novos, calcula o ETA e o risco de atraso com os modelos treinados e envia-os à API; a API (`Api_service/`, T16) guarda-os e gere os alertas. Os modelos estão descritos em `docs/modelos.md`; o formato das previsões, em `docs/data_contract.md` §9.

## 1. Como correr

Em Docker Compose (o modo normal: coletor, API e worker no mesmo volume `iacd-data`):

```powershell
docker compose up -d --build collector api worker
# Modelos de produção e o histórico deles, copiados para o volume (secção 4):
docker compose cp C:\IACD_data\models\eta_<carimbo>.joblib worker:/data/models/
docker compose cp C:\IACD_data\models\risk_<carimbo>.joblib worker:/data/models/
docker compose cp C:\IACD_data\datasets\history_<data>.json worker:/data/models/
docker compose cp C:\IACD_data\models\eta_<carimbo>.json worker:/data/models/
docker compose cp C:\IACD_data\models\risk_<carimbo>.json worker:/data/models/
docker compose ps                     # os três "healthy"
docker compose logs -f worker         # uma linha por ciclo
```

No PC, para verificar (não envia nada à API; só acrescenta linhas a `vehicle_matches`, como o `features.py`):

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"
python Demo/worker.py --once --dry-run
python Demo/worker.py --api-url http://127.0.0.1:8000      # a enviar para uma API local
```

Opções: `--interval` (ou `WORKER_INTERVAL_S`, 10 s), `--api-url` (ou `API_URL`), `--models-dir`, `--eta-model` e `--risk-model` (um par fixo em vez do mais recente), `--once`, `--dry-run`. A chave da API vem de `INTERNAL_API_KEY`.

## 2. Um ciclo

A cada `WORKER_INTERVAL_S` (10 s):

1. **Matching:** `matcher.run_historical` com uma janela das últimas 3 h. Só os relatos novos são processados; os outros já estão em `vehicle_matches`.
2. **Viagens:** `arrivals.load_trips` (com a mesma janela), `trip_events` e `features.build_index`, com as medianas do `history_<data>.json` dos modelos. É o código que construiu os dados de treino, por isso as features são calculadas da mesma maneira. As 3 h cobrem viagens inteiras, os headways e os atrasos dos autocarros da frente.
3. **Relatos a prever** (secção 3), com `report_features`. Tal como no treino, o worker verifica que nenhuma informação usada é posterior ao relato.
4. **Previsões:**
   - ETA para cada paragem à frente cuja mediana do tempo de viagem fica dentro de 30 min (o horizonte de treino do ETA);
   - um risco por relato (`risk_features`), igual para todas as paragens desse relato.
5. **Envio:** um pedido `POST /predictions/batch` por ciclo (até 5 000 previsões por pedido), com o cabeçalho `X-API-Key`.
6. **Estado:** reescreve `/data/worker_status.json` e escreve uma linha no log.

Cada previsão leva:
- `observation_id`, `vehicle_id`, `line`, `direction` (TfL) e `stop_id` (ATCO);
- `recorded_at` e `fetched_at` (o primeiro fetch do relato);
- `eta_seconds`, contado a partir do `recorded_at`;
- `delay_risk` e `horizon_min` = 15;
- `model_version` = `eta-…+risk-…`, os dois modelos;
- as três features que explicam os alertas (velocidade, atraso no segmento, rácio de headway), com `null` quando não há valor.

## 3. Que relatos são previstos

- **Só o último relato de cada autocarro.** Se o autocarro tem duas viagens recentes (mudou de viagem no terminal), conta a mais recente.
- **Cada relato uma vez.** O BODS repete relatos em vários ciclos; o worker guarda em memória os que já enviou.
- **Só relatos frescos:** agora − `recorded_at` ≤ 300 s (`LIVE_MAX_STALENESS_S`, contrato §4).
- **Fora:**
  - relatos depois do fim da rota, quando o autocarro está parado no terminal (a mesma regra do dataset de risco, `modelos.md` §2.2);
  - relatos que não estão entre duas paragens do ramo.

## 4. Modelos: instalar e trocar

- **Quais:** o worker usa o par mais recente de modelos de **produção** (`role = deployment`, `modelos.md` §1.7) que partilham o mesmo `history_<data>.json`. Ou seja, os dois modelos treinados no mesmo export `--test-frac 0`.
- **Onde procura o histórico:** primeiro na pasta dos modelos, depois em `datasets/`.
- **Ordem de cópia:** primeiro os `.joblib` e o histórico, por fim os `.json`. O worker descobre os modelos pelos `.json` e ignora um `.json` cujo `.joblib` ainda não chegou.
- **Troca sem reinício:** a pasta é verificada a cada 60 s; um par novo é carregado e passa a ser usado. É assim que entram os modelos finais de 14/12/2026.
- **Se a carga falhar** (por exemplo, um ficheiro a meio da cópia), o worker continua com os modelos que tem, regista o erro uma vez e não volta a tentar esse par.
- **Sem modelos:** o estado é `waiting_for_models` e o serviço fica `unhealthy` até aparecerem.

### 4.1 Integração dos modelos finais na VM do DEI — 14/12/2026

No Compose operacional `iacd`, o worker passou de `eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z` para `eta-t12.1-20261214T124220Z+risk-t13.1-20261214T124242Z`. O par treinado sobre o snapshot final usa o histórico comum `history_20261214T1233Z.json`. O treino usou Python 3.14.7. O worker carregou o par em staging com Python 3.14.11, scikit-learn 1.9.1, joblib 1.6.0, NumPy 2.5.4 e pandas 3.0.5. [Estado inicial](../reports/t17/baseline.json) e [carregamento no volume](../reports/t17/staged.json).

| Artefacto | SHA-256 verificado em staging e após publicação |
|---|---|
| `eta_20261214T124220Z.joblib` | `4e7e0dd940a5d95ea7fec65191f246ccd768eb21a5ac6d4c8630a766da26f8ce` |
| `eta_20261214T124220Z.json` | `fc558ec77eb087f1fb66d012e125be47ef4e4727f28b55a9d3dd7c0a059d3113` |
| `history_20261214T1233Z.json` | `15806dcaa7cfbba20d073fefb925ed98d4fcb263349f40a74f522ae8990a3cc1` |
| `risk_20261214T124242Z.joblib` | `8c4fe9ef143241a13a3e515f1ce1730520ae7eb70d697c1d443c516b090d9a2d` |
| `risk_20261214T124242Z.json` | `3a269d21ebf7ec66810d3397561258427f0cfbffad54dedff3542122f0138fc9` |

A publicação seguiu a ordem da secção 4, com os binários e o histórico primeiro e os metadados JSON em último lugar. Os checkpoints identificam os ficheiros selecionados e os hashes antes e depois da publicação. O intervalo entre a publicação às 13:26:34.474620 UTC e a troca registada pelo worker foi de **55,639 s**. [Publicação](../reports/t17/published.json) e [evento de hot reload](../reports/t17/hot_reload.json).

```text
worker-1  | 2026-12-14T13:27:30.113466865Z 2026-12-14T13:27:30Z models switched to eta-t12.1-20261214T124220Z+risk-t13.1-20261214T124242Z (history history_20261214T1233Z.json), was eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z
```

Às 13:27:50 UTC, a consulta registou **395 previsões reais** da versão final na janela após a troca, distribuídas pelas linhas 38 (83), 73 (110) e 158 (202). O worker manteve o mesmo ID, instante de arranque e zero reinícios. [Checkpoint SQL anterior à publicação](../reports/t17/before_publication.json) e [contagens por versão e linha](../reports/t17/hot_reload.json).

Para aplicar os thresholds finais de risco (`medium=0.27`, `high=0.46`), a equipa recriou apenas a API. Os identificadores pseudonimizados permitem seguir a API de `contentor-01` para `contentor-05`. Worker, collector e PostgreSQL conservaram identidade, `StartedAt` e `RestartCount=0`. Às **13:35:21.802 UTC de 14/12**, os quatro serviços estavam saudáveis, o worker tinha enviado previsões com o par final e a API expunha os dois novos thresholds. [Configuração anterior](../reports/t17/before_api.json), [recriação da API](../reports/t17/api_recreated.json) e [estado estabilizado](../reports/t17/final.json).

Os cinco ficheiros de 06/12 ficaram em `/data/models/.archive/20261206` com os hashes verificados. Para um rollback, é preciso restaurar o conjunto arquivado e retirar da seleção os metadados finais mais recentes, depois confirmar a versão carregada e novas previsões reais. A evidência documenta o arquivo e a sua integridade. O rollback permanece por ensaiar. [Arquivo](../reports/t17/archive.json), [manifesto anterior](../reports/t17/SHA256SUMS_20261206.txt) e [manifesto final](../reports/t17/SHA256SUMS_20261214.txt).

## 5. Degradação

Nenhum ciclo pára o worker:

| Situação | Comportamento |
| :--- | :--- |
| API em baixo, timeout ou resposta de erro | Regista o erro e descarta as previsões desse ciclo (só servem frescas). O ciclo seguinte tenta de novo. Estado `api_error` |
| Base de dados ocupada ou indisponível | O ciclo é saltado e a ligação é reaberta no seguinte. Estado `db_error` |
| Coletor parado, ou noite sem autocarros | Não envia nada. O estado mostra a idade do relato mais recente (`newest_report_age_s`) |
| Topologia ainda não descarregada (volume novo) | Estado `waiting_for_topology` |
| Outro erro | Regista o traceback e segue |
| Ctrl+C / `docker compose stop` (SIGINT) | Fecha a base de dados e grava o estado `stopped` |

Ao reiniciar, a memória dos relatos enviados perde-se. Por isso, os últimos relatos com menos de 300 s são enviados uma segunda vez, o que não tem efeito na API: a previsão mais recente de cada autocarro é a que conta.

## 6. Saúde e latência

- **`worker_status.json`** tem:
  - o estado, o fim e a duração do último ciclo, e os modelos;
  - quantos relatos e previsões houve, se o envio correu bem (`post_ok`) e as contagens de alertas que a API devolveu;
  - a latência em segundos, desde o primeiro fetch do relato e desde a hora GPS até ao fim do envio (p50 / p95 / máximo);
  - o último erro.
- **`python healthcheck.py worker`** (o health check do Compose) dá saudável quando:
  - um ciclo terminou há ≤ 120 s;
  - há modelos carregados;
  - o último envio, se houve, não falhou.
- **Latência do fetch à previsão:** a API também guarda `fetched_at` e `predicted_at` de cada previsão na sua base (PostgreSQL no Compose, `predictions.db` numa execução local). É daí que o `Demo/validation.py` (T20) tira a latência. Os testes de falhas (API parada ou congelada, reinícios, rede, base bloqueada) estão no `Demo/resilience.py`. Ver `docs/validacao.md`.

**Teste ponta a ponta (07/12/2026, 01:10 UTC, projeto Compose descartável, base de dados nova):**
- os modelos foram carregados no ciclo seguinte à cópia;
- latência do fetch ao envio: p50 3–8 s em regime normal (no primeiro ciclo, 23 s);
- um ciclo demora cerca de 0,1 s, com 23 viagens;
- o worker usou cerca de 130 MiB de memória;
- com a API parada 40 s, houve dois ciclos `api_error` e o worker recuperou sozinho.

No PC, sobre a base de dados real (249 viagens em 3 h), o primeiro ciclo demorou 2 s.

## 7. Alertas (T16)

O risco é do autocarro, por isso há **no máximo um alerta aberto por autocarro** (`vehicle_id`). A cada previsão nova, a API olha para a da paragem mais próxima:

| Risco | Alerta aberto do autocarro | Ação |
| :--- | :--- | :--- |
| ≥ `ALERT_RISK_MEDIUM` | não há | **abre** (nível `high` a partir de `ALERT_RISK_HIGH`) |
| ≥ `ALERT_RISK_MEDIUM` | há | **atualiza**: nível, risco, motivos, paragem, reporte, `updated_at` |
| < `ALERT_RISK_MEDIUM` − `ALERT_CLEAR_MARGIN` | há | **fecha** (`closed`) |
| entre os dois | há | **mantém** (histerese: um risco a oscilar à volta do limiar não abre e fecha alertas a cada ciclo). Nível, risco e motivos ficam; só o `updated_at` avança |

- Um alerta aberto sem atualização durante `ALERT_EXPIRE_S` (300 s) passa a `expired`: o autocarro deixou de ser previsto (fim da viagem, sinal perdido, worker parado).
  - Até ao T18, um alerta na histerese não era atualizado e expirava ao fim de 300 s, embora o autocarro continuasse a ser previsto. Agora conta como atualizado; a resposta do `POST /predictions/batch` conta-o nos alertas ativos.
- Os alertas fictícios (`USE_MOCK_DATA`) não expiram.
- `GET /alerts` mostra os abertos; `?status=closed|expired|all` mostra o histórico.
- Os motivos (velocidade baixa, atraso no segmento, headway) explicam o alerta mas nunca o criam sozinhos.
- **Limiares:**
  - no Compose operacional da VM, a API aplica `ALERT_RISK_MEDIUM=0.27` e `ALERT_RISK_HIGH=0.46` desde 14/12 (§4). Os valores por omissão são 0,50 e 0,75. A margem de fecho por omissão é 0,05 e a expiração é de 300 s. [Estado estabilizado](../reports/t17/final.json).

**Outras mudanças na API:**
- `GET /predictions/latest` devolve as previsões do último relato de cada autocarro, até `PREDICTION_MAX_AGE_S` (300 s), ordenadas por linha, autocarro e ETA. `/lines` usa-as em vez das últimas 500 linhas gravadas.
- **Retenção:** previsões com mais de `PREDICTIONS_RETENTION_H` (24 h) são apagadas, no máximo de 10 em 10 min. O worker grava cerca de um milhão por dia em hora de ponta. O backtest (T18) usa os datasets, não estas linhas.
- **Dashboard:**
  - mostra a próxima paragem de cada autocarro (ETA, risco, número de paragens previstas, modelo, idade);
  - nos alertas, mostra o autocarro, desde quando o alerta está aberto e a última atualização;
  - as cores do risco seguem os limiares da API (`/health`).

## 8. Limitações

- **Arranque a frio.** No Compose, a base de dados do volume começa vazia, sem histórico recente. Na primeira meia hora faltam headways e atrasos dos autocarros da frente (valores em falta, que o modelo aceita).
- **Recolha de treino no PC.** Antes do congelamento, o coletor do PC e o do Compose usavam a mesma chave BODS. A execução definitiva de resiliência coordenou a paragem e a retoma do coletor operacional. [Medição e quotas](validacao.md).
- **Medianas.** São as do `history_<data>.json` do PC, com os códigos ATCO das paragens. Se a TfL mudar paragens de uma linha, os segmentos novos usam o recurso de comprimento ÷ velocidade.
- **Nomes das paragens.** O dashboard mostra os códigos ATCO, não os nomes.
