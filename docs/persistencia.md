# Persistência, migração e robustez (T05)

**Estado:** T05 implementada e validada em ambiente de desenvolvimento a 08/12/2026; revisão/integração por PR e validação final da implantação pendentes.
**Referência inicial:** `d4d2d21` (main), `docs/data_contract.md`, `docs/cobertura_dados.md` e `docs/validacao.md`.

## Decisão de engenharia

**Requisito:** T05, FR-07, NFR-03, NFR-04 e CON-01. Preservar dados e rastreabilidade entre reinícios e suportar a escrita concorrente dos serviços.

**Decisão:** PostgreSQL 17 para a persistência operacional, num volume Docker dedicado. O SQLite mantém-se como formato de snapshot histórico para os scripts de treino e backtest existentes, até eventual migração explícita dessas ferramentas. Não alterar a recolha ativa do Ricardo nem os snapshots destinados ao treino final.

**Justificação:** PostgreSQL oferece transações e concorrência entre clientes sem depender da partilha de ficheiros SQLite entre contentores. A migração por cópia reduz o risco de perda de histórico e permite testar sem interromper a recolha.

**Trade-off:** um serviço adicional, credenciais e adaptação de SQL/acesso à BD; manutenção de dois formatos durante a transição. Não introduzir PostGIS nesta fase: o matching usa coordenadas WGS84 e algoritmos Python já existentes; só reavaliar se medições demonstrarem necessidade de consultas espaciais na BD.

## Preparação confirmada (08/12/2026)

- Compose original: collector, Countdown e API saudáveis; worker sem artefactos de produção validados.
- Backups independentes de `bus_data.db` e `predictions.db`, `PRAGMA quick_check` com resultado `ok` em ambos.
- PostgreSQL 17.12 inicializado; ligação a `iacd` com utilizador `iacd` confirmada; nenhuma tabela existente no ensaio inicial.
- A porta 5432 não está publicada no host. `.env` ignorado pelo Git.
- A inspeção inicial identificou um volume chamado `postgres-data` sem prefixo. A declaração do volume foi corrigida, e `docker inspect` confirmou `iacd-t05_postgres-data` montado em `/var/lib/postgresql/data`. Não eliminar os volumes anteriores sem confirmar o seu conteúdo.

Contagens observadas no snapshot local de Francisco (não é a recolha histórica do Ricardo):

| Tabela | Registos |
| --- | ---: |
| raw_payloads | 198 |
| vehicle_observations | 5420 |
| route_stops | 217 |
| route_geometry | 1265 |
| countdown_snapshots | 60 |
| countdown_predictions | 5307 |
| line_disruptions | 1 |
| predictions | 0 |
| alerts | 0 |
| Total | 12468 |

`vehicle_matches` e `observed_arrivals` não existiam nesta cópia; serão criadas vazias no destino. A importação de desenvolvimento terminou com sucesso em 08/12/2026. A consulta PostgreSQL confirmou exatamente estas contagens e zero linhas nas duas tabelas derivadas; total de 12 468 registos e 11 tabelas. A ferramenta de migração verificou contagens, intervalos de IDs e hashes antes do commit. Os três serviços de recolha/API do Compose original continuavam saudáveis. O worker ainda não tinha inferência validada.

## Migração de desenvolvimento (procedimento)

1. Criar uma cópia consistente de cada BD via `sqlite3.Connection.backup`; guardar fora do Git. Não copiar uma BD SQLite ativa sem a API de backup. Os dois backups são consistentes individualmente, não constituem uma transação atómica entre bases.
2. Usar exclusivamente o projeto Compose `iacd-t05` e o volume `iacd-t05_postgres-data`; não alterar o projeto `iacd`.
3. Criar o esquema `infra/postgres/schema.sql` e importar as cópias com `infra/postgres/migrate_sqlite_to_postgres.py` (Python standard library + psql no contentor). A ferramenta abre os snapshots em modo read-only/immutable, verifica esquema, integridade e referências e calcula SHA-256. Recusa tabelas não previstas ou colunas diferentes; as duas tabelas derivadas podem estar ausentes.
4. A importação usa COPY numa transação, preserva IDs e valores, repõe as sequências de identity (incluindo o maior ID histórico de sqlite_sequence), verifica contagens e extremos das chaves primárias antes do commit. No modo original, se já existir uma tabela de destino, não continua a importação. No Compose consolidado, usar --empty-schema apenas no esquema inicializado vazio. Em ambos os modos, um erro impede o commit. Não usa DROP/TRUNCATE.
5. Validar o resultado com queries PostgreSQL; manter os originais e os hashes. Os caminhos `file_path` são preservados como metadados; o arquivo raw não é copiado pelo script. Transferir os ficheiros raw separadamente se forem necessários para backfill e validar os caminhos no destino.

```powershell
python infra/postgres/migrate_sqlite_to_postgres.py --snapshot-dir $snapshot --check-only
python infra/postgres/migrate_sqlite_to_postgres.py --snapshot-dir $snapshot --empty-schema
```

A migração é uma carga inicial numa base vazia, não uma ferramenta de sincronização incremental ou de junção de recolhas. Não juntar bases de origens distintas através de IDs locais.

### Compatibilidade de dados

- Nomes, identificadores, chaves estrangeiras existentes e unicidade conforme o esquema de `d4d2d21`.
- IDs `BIGINT GENERATED BY DEFAULT AS IDENTITY`, preservando IDs originais.
- `DOUBLE PRECISION` para valores SQLite REAL, incluindo coordenadas GPS.
- Datas UTC ISO 8601 e JSON mantidos como TEXT nesta primeira fase, para não alterar o contrato atual; validar ordenação temporal e equivalência dos formatos ao adaptar as queries. As flags numéricas mantêm-se inteiras. **Melhoria futura:** avaliar `TIMESTAMPTZ` (comparações temporais, fusos, índices) e `JSONB` (consulta e indexação de features/reasons) após validar o contrato e as queries existentes. Não converter automaticamente os snapshots históricos. Só adotar se houver benefício mensurável e uma migração testada.
- Preservar as repetições entre ciclos: consumidores utilizam snapshots por `fetched_at`. Não impor unicidade global de `(vehicle_ref, recorded_at)` sem rever o comportamento da recolha e do matching.

## Integração operacional (em validação)

- `Demo/storage.py` fornece a ligação psycopg, linhas compatíveis com os consumidores atuais e os parâmetros SQL existentes. Os casos de SQL específicos de cada motor são tratados nos pontos de utilização, não num tradutor SQL geral.
- Collector, Countdown, worker, API e healthchecks selecionam PostgreSQL com `IACD_DB_BACKEND=postgres`. SQLite continua a ser o default dos scripts e testes históricos. O worker/Countdown com `--db` explícito usam SQLite; os scripts de treino e backtest continuam a utilizar o snapshot do Ricardo, não a recolha de desenvolvimento.
- O ensaio inicial usou um override temporário com `-p iacd-t05`, imagens `:t05` e porta 8001; a configuração definitiva consolida essa ligação no Compose da raiz. O volume já migrado é preservado, e o entrypoint só inicializa o esquema em volumes novos.
- As falhas de ligação/SQL no collector e no Countdown invalidam a conexão PostgreSQL; o próximo ciclo tenta ligar de novo. Não repetir automaticamente uma transação cujo resultado de commit seja incerto. A política de retenção existente das previsões mantém-se; o ensaio PostgreSQL confirmou a eliminação da previsão operacional antiga e a conservação das restantes. O matcher conserva uma correspondência por observação através de `ON CONFLICT`.
- Não executar vários coletores BODS com a mesma chave sem coordenação de quotas. Durante o cutover local, parar apenas os coletores locais originais e confirmar as novas escritas; a recolha do Ricardo continua intacta. Guardar os snapshots originais e o arquivo raw durante a validação. O PostgreSQL de desenvolvimento usa a role criada pelo contentor; definir privilégios mínimos e segredos do ambiente partilhado antes do deployment definitivo.
- O teste unitário da camada de ligação (`Demo/tests/test_storage.py`) passou localmente com mocks e SQLite. Os cinco testes unitários também passaram no PC de Francisco. Os ensaios operacionais seguintes confirmam a execução real com psycopg; a validação E2E com os modelos finais continua pendente.

## Evidência observada no PC de Francisco (08/12/2026)

| Ensaio | Resultado |
| --- | --- |
| Importação de cópias | 11 tabelas, 12 468 registos; contagens coincidentes |
| Matching PostgreSQL | 5 420 observações, 171 reportes distintos, 5 249 repetições, 0 sem matching; 171 linhas em vehicle_matches |
| Recolha e topologia | 5 732 observações e 5 696 previsões Countdown às 04:56 UTC; 217 paragens e 1 265 vértices preservados, seis combinações linha/sentido |
| API de consulta | /health OK e /vehicles devolveu dados do snapshot |
| API de escrita | POST /predictions/batch HTTP 201; uma previsão e um alerta high/open persistidos, IDs gerados; dados fictícios removidos |
| Retenção de previsões | Base temporária: 3 linhas antes, 1 removida (operacional com 25 h), 2 mantidas (recente e mock antigo); base de teste eliminada |
| Falha de rede | Falhas DNS TfL e BODS; retomaram pedidos sem intervenção; topologia anterior permaneceu intacta |
| PostgreSQL parado ~45 s | AdminShutdown nos dois coletores; PostgreSQL saudável após arranque; observações 6 564 às 05:03:20 → 6 723 às 05:05:00; Countdown com 6 707 linhas e timestamp 05:04:19; /health OK sem reiniciar manualmente os clientes |

As contagens de recuperação incluem ciclos antes/depois da falha; não medem perda de reportes nem tempo exato de recuperação. Não foi medida a latência de inferência neste ensaio: o worker reportava `waiting_for_models`, sem erro de BD. Os resultados da T20 anteriores permanecem resultados SQLite.

## Consolidação e retenção

- O Compose definitivo usa PostgreSQL por omissão, inicializa `infra/postgres/schema.sql` apenas num volume novo e conserva os volumes existentes. Durante o cutover manter `-p iacd-t05` para reutilizar o volume validado; não mudar nomes de projeto sem backup/migração explícita. O override temporário deixa de ser necessário. `IACD_IMAGE_TAG` permite manter as imagens de teste separadas (por omissão `latest`).
- Importação para esquema inicializado vazio: arrancar **apenas** PostgreSQL no projeto de desenvolvimento `iacd-t05`, parar todos os clientes e usar `--empty-schema` no utilitário. Todas as tabelas são bloqueadas e têm de estar vazias. O modo sem essa flag continua a recusar tabelas existentes. Nunca voltar a importar para o destino que já contém dados.
- Retenção: previsões operacionais antigas são eliminadas após `PREDICTIONS_RETENTION_H` (24 h); o raw BODS (`none` por omissão no Compose) e Countdown (`gzip`) pode ser limpo pelo collector de hora a hora (`RAW_RETENTION_DAYS`, 14 por omissão no Compose; 0 desativa). A limpeza afeta apenas ficheiros reconhecidos e antigos, não as linhas normalizadas, os metadados raw nem a topologia. Um `file_path` antigo pode já não existir. Guardar a cópia necessária para backfill e nunca apagar o histórico de treino antes do congelamento. Nos scripts host, a limpeza está desativada por omissão. A retenção normalizada deve ser decidida após o treino final, com base em cobertura e capacidade de disco.
- Backoff exponencial até 300 s (ou intervalo base se superior) em falhas de recolha/BD; o intervalo normal volta após um pedido bem-sucedido. Os pedidos de disrupções conservam o próprio intervalo; não há repetição imediata nem garantia de recuperar amostras perdidas durante uma falha.
- Backup PostgreSQL: `pg_dump -Fc` para um ficheiro dentro do contentor e `docker compose cp` para fora da máquina; guardar raw/modelos separadamente. Os snapshots do Ricardo continuam em SQLite e são a fonte do treino final. A exportação PostgreSQL → SQLite para futuro retreino não está implementada nesta fase.
- A ferramenta de validação seleciona o backend dentro do serviço e mascara `POSTGRES_PASSWORD`; a sonda de resiliência PostgreSQL usa apenas uma rede/projeto descartável `iacd-test*`. Não correr o ensaio de falhas no ambiente operacional. O ensaio automatizado PostgreSQL exige modelos e ainda não foi executado.

## Critérios

- [x] Migração por cópia e preservação do contrato, IDs, volumes e contagens.
- [x] Recolha, matching, leitura/escrita API, deduplicação no matching, retenção de previsões e recuperação após paragem do PostgreSQL, ensaiados em ambiente de desenvolvimento.
- [x] Compose consolidado, testes unitários de backoff e limpeza raw, regressão Demo (163/163) e API (48/48); relatório de leitura gerado (sem inferência real).
- [ ] Revalidar inferência com modelos reais e latência T20 no ambiente final; confirmar os snapshots de treino e deployment T19.
- [ ] Revisão/PR e validação do ambiente partilhado (incluindo política de credenciais e espaço de disco).

## Fecho do ensaio de desenvolvimento (08/12/2026)

- Backup lógico PostgreSQL por `pg_dump -Fc`, copiado para fora do repositório, antes da consolidação.
- Compose definitivo: cinco serviços e dois volumes. O volume `iacd-t05_postgres-data` foi mantido. Após a reconstrução, 11 092 observações às 05:43 UTC; leitura posterior pelo worker: 11 257 observações e topologia das linhas 38, 73 e 158.
- PostgreSQL, Collector, Countdown e API saudáveis; `/health` com modo mock desativado e limiares 0,50/0,75. Worker a executar ciclos de 10 s em `waiting_for_models`, sem erro; ligação PostgreSQL e consulta da topologia confirmadas. Isto não equivale a validar a inferência.
- Regressão antes do complemento das sondas de resiliência: 163 testes Demo e 48 testes API, todos aprovados. Backoff e limpeza raw validados por testes unitários; a recuperação real após paragem do PostgreSQL foi medida antes da consolidação. Não se mediu uma janela de retenção raw de 14 dias em produção.
- `validation_20261208T054856Z.md` e ficheiros JSON/logs associados gerados localmente. Sem os modelos finais, não constituem prova da meta de latência NFR-01. Não publicar relatórios que contenham credenciais.
- `resilience.py`: apenas projetos descartáveis `iacd-test` ou `iacd-test-*`; se um projeto/volume/rede já existir, só se permite reutilizar explicitamente com `--reuse --keep`. A sonda usa PostgreSQL na rede de teste e o cenário `postgres_stop` substitui os locks SQLite por omissão. O ensaio automatizado completo ainda exige modelos e coordenação das quotas BODS (T20).
- A recolha e os snapshots SQLite do Ricardo não foram alterados. Dados normalizados preservados até decisão de retenção após o treino. A exportação inversa PostgreSQL → SQLite para retreino futuro não faz parte deste ensaio.
