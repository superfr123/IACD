# API, Alertas e Dashboard (parte do João)

Cobre T08 (API + dashboard), o núcleo de T14 (persistência) e T16 (alertas). A T10
(meteorologia) saiu do âmbito a 07/12/2026.

## Correr localmente (Windows / PowerShell, a partir de IACD/Api_service)
No Compose a API corre no serviço `api` (README da raiz, §8); isto é para desenvolvimento.

    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    pip install -r requirements.txt
    uvicorn app.main:app --reload
    # Dashboard: http://127.0.0.1:8000    Docs: http://127.0.0.1:8000/docs

Opcional: `$env:OPENWEATHER_API_KEY="a_tua_chave"` antes do uvicorn para ativar o `/weather`
e os motivos de chuva/visibilidade nos alertas (fora do âmbito). O dashboard já não mostra a
meteorologia (16/12/2026).
Para ver autocarros reais no dashboard, corre antes `python Demo/collector.py --once`
(a API lê `Demo/data/bus_data.db` só em leitura; caminho em `BUS_DATA_DB`).

As versões fixadas em `requirements.txt` instalam em Python 3.14 (o `pydantic==2.10.4`
anterior não tinha pacote para 3.14).

## Testes
    python -m unittest discover -s tests -v
    # Os testes de contrato HTTP precisam de: pip install -r requirements-dev.txt
    # (sem isso aparecem como 'skipped')

## Contrato
| Método | Rota | Quem usa |
|---|---|---|
| GET | /health | healthcheck do Compose (T15) e sondas do Kubernetes (T19) |
| GET | /predictions?line=&limit= | clientes: as últimas previsões recebidas |
| GET | /predictions/latest?line= | dashboard: a última previsão de cada autocarro para cada paragem à frente (até `PREDICTION_MAX_AGE_S`) |
| POST | /predictions (header X-API-Key) | testes / clientes simples |
| POST | /predictions/batch (header X-API-Key) | worker de inferência (T17): um ciclo num pedido |
| GET | /alerts?line=&limit=&status= | dashboard: abertos por omissão; `status=closed\|expired\|all` para o histórico |
| GET | /vehicles?line= | dashboard (dados reais do collector) |
| GET | /lines | estado de todas as linhas (dashboard) |
| GET | /lines/{line}/status | estado de uma linha (404 se sem dados) |
| GET | /weather | contexto meteorológico (fora do âmbito; o dashboard já não o usa) |

Corpo do POST /predictions: ver `PredictionIn` em `app/schemas.py`. O `/predictions/batch`
recebe `{"predictions": [PredictionIn, ...]}` (1 a 5000), grava tudo numa transação e avalia
o alerta uma vez por `observation_id` (a previsão da paragem com menor `eta_seconds`), porque o
risco é do autocarro e não da paragem. Responde com `stored`, `alerts` (alertas ativos depois do
lote, incluindo os mantidos na histerese, por nível em `high` / `medium`), `opened` e `closed`.

**Ciclo de vida dos alertas (T16):** no máximo um alerta aberto por autocarro (`vehicle_id`).
Uma previsão com risco ≥ `ALERT_RISK_MEDIUM` abre o alerta ou atualiza o que está aberto
(nível, risco, motivos, paragem, `updated_at`); um risco abaixo de
`ALERT_RISK_MEDIUM − ALERT_CLEAR_MARGIN` fecha-o (`closed`); entre os dois fica como está,
mas o `updated_at` avança (T18). Sem atualização durante `ALERT_EXPIRE_S` passa a `expired`:
o autocarro deixou de ser previsto. Pormenores e variáveis em
`docs/servico_inferencia.md` §7.

- `recorded_at` (obrigatório, com fuso): instante do reporte GPS usado. O `eta_seconds`
  conta a partir daqui (`docs/data_contract.md` §9).
- `fetched_at` (opcional): quando o coletor obteve esse reporte; serve para medir a
  latência da recolha até à previsão (T20).
- O GET devolve ainda `predicted_at` (quando a API recebeu a previsão),
  `expected_arrival` = `recorded_at` + `eta_seconds` e `freshness_s` = agora − `predicted_at`.
  O dashboard mostra o tempo que falta até `expected_arrival`.
- Uma `predictions.db` criada antes destas colunas recebe-as no arranque (ficam nulas nas
  linhas antigas). O mesmo para `vehicle_id`, `updated_at` e `closed_at` dos alertas (T16).
- Previsões com mais de `PREDICTIONS_RETENTION_H` horas (24) são apagadas.
- `/health` devolve também os limiares de alerta em uso (o dashboard usa-os nas cores).

## Requisitos cobertos
FR-06 (alertas explicados), FR-07 (observation_id, predicted_at, model_version),
FR-08 (API + dashboard), NFR-02 (limiares por variável de ambiente) e NFR-03 (robustez).
FR-03 (meteorologia) foi retirado do âmbito.

## Persistência (T05)
O `repository.py` e a leitura de veículos usam PostgreSQL no Compose (`IACD_DB_BACKEND=postgres`);
numa execução local e nos testes usam SQLite (`predictions.db` e `Demo/data/bus_data.db`). Com a
base de dados em baixo, a API responde 503 e o `/health` diz `db_unavailable`. Ver
`docs/persistencia.md` na raiz.

## Por fazer
- Autenticação do dashboard (identity provider do diagrama) — fora do MVP.

A meteorologia (T10) saiu do âmbito a 07/12/2026: `app/weather.py` continua a servir o `/weather` e
os motivos dos alertas quando há chave (o cartão do dashboard foi retirado a 16/12/2026), mas não entra no modelo. Sem chave (o caso
do Compose) não tem efeito. O Dockerfile da API foi feito no T15.
