# Evidências definitivas T20

Validação do Compose `iacd` e resiliência do Compose descartável `iacd-test`. Os originais estão em `/srv/iacd/reports/`, com as evidências de resiliência em `T20_definitiva_mdz45tdw/`. A auditoria usou os ficheiros existentes e uma verificação operacional de leitura em 2026-12-16T22:38:46.469089+00:00. Os relatórios originais ficaram intactos.

## Validação operacional

O JSON regista a versão `t20.2` e uma janela nominal de 24 h. A cobertura efetiva foi **23 h 59 min 51 s** (23.997490892741414 h), de 2026-12-14T23:53:20+00:00 a 2026-12-15T23:53:11+00:00. Foram contabilizados **57692 relatos, 868747 previsões**, 3282 ciclos e 84 veículos. A contagem **865 534** é atribuída no pedido à consulta SQL da sessão anterior. A consulta e a sua saída não acompanham os ficheiros auditados. A diferença é de 3 213 previsões e os critérios de contagem da consulta anterior não puderam ser reconciliados com o campo `latency.predictions` (fonte `iacd/api (runtime backend)`).

**NFR-01 cumprido**. Latência entre recolha e gravação da previsão em segundos, p50 6.700380086898804, p95 10.39549994468689, p99 10.902840852737427, máximo 50.92482900619507. Fração em até 30 s de 0.9968799833599112 (99.687998335991%), com 180 relatos acima de 30 s. Zero warnings, gaps e relatos sem `fetched_at` no JSON.

A cobertura live foi **309/327 em 12 amostras**, ou 94.495412844037%, com zero erros. A idade das previsões live teve p50 28.6 s, p95 154.93999999999963 s, p99 258.26000000000016 s e máximo 290.4 s. Para GPS live os valores foram 62.18088436126709, 182.89381241798364, 292.23547997474685 e 324.42879581451416 s. A latência entre o instante GPS e a gravação nas 24 h teve p50 33.98176550865173, p95 49.575197756290436, p99 52.502760887145996 e máximo 122.43668389320374 s.

| Linha | Relatos | Recolha → gravação p50 (s) | p95 (s) | Máx. (s) | Fração ≤30 s | GPS → gravação p50 (s) |
|---|---:|---:|---:|---:|---:|---:|
| 38 | 13523 | 6.692873954772949 | 10.331596851348877 | 40.09837794303894 | 0.9971899726392073 | 33.960366010665894 |
| 73 | 22949 | 6.723909139633179 | 10.397670984268188 | 40.099618911743164 | 0.9969933330428341 | 33.629010915756226 |
| 158 | 21220 | 6.694523811340332 | 10.504655838012695 | 50.92482900619507 | 0.996559849198869 | 34.22082495689392 |

| Início UTC (15/12) | Relatos acima de 30 s | Máx. (s) |
|---|---:|---:|
| 01:06:40 | 7 | 33.511088132858276 |
| 01:44:20 | 3 | 37.636340856552124 |
| 02:05:40 | 1 | 36.80777883529663 |
| 02:16:20 | 1 | 45.9412100315094 |
| 05:11:00 | 6 | 40.099618911743164 |
| 05:21:30 | 3 | 39.20446515083313 |
| 05:28:40 | 10 | 38.30509686470032 |
| 08:10:00 | 38 | 37.54086995124817 |
| 11:48:01 | 43 | 36.880188941955566 |
| 12:04:11 | 1 | 50.92482900619507 |
| 12:38:01 | 1 | 30.82021999359131 |
| 13:07:41 | 42 | 35.84269309043884 |
| 22:27:51 | 24 | 40.09837794303894 |

Os 13 episódios correspondem a 13 ciclos. O campo `cause` é nulo em todos. O excerto guardado tem 100 linhas, com arranques, avisos/erros selecionados e a cauda dos logs. A correlação de ±120 s encontrou zero linhas junto aos episódios. As sete ocorrências de «429 predictions posted» são contagens de previsões. Os excertos disponíveis de ambos os ensaios não mostram respostas HTTP 429. A causa dos episódios fica indeterminada.

## Resiliência

**9/9 executados e aprovados**. Duração reportada 13.0 min (2026-12-16T00:18:15+00:00 a 2026-12-16T00:31:17+00:00), arranque a frio 226.1 s e espera pela primeira previsão 212.0 s. Exit code 0, interrupção nula, limpeza concluída e lista de erros de limpeza vazia. Os tempos de recuperação e a duração efetiva da falha provêm dos campos `recovery` do JSON.

| Cenário | Falha (s) | API (s) | Serviços healthy (s) | BODS (s) | Previsões (s) | p95 primeiro ciclo (s) |
|---|---:|---:|---:|---:|---:|---:|
| auth | 0.0 | 0.9 | 0.9 | 16.4 | 19.5 | 3.0 |
| api_stop | 60.2 | 3.0 | 6.0 | 3.5 | 11.6 | 8.0 |
| api_pause | 40.1 | 1.9 | 31.9 | 17.4 | 0.2 | 8.0 |
| worker_restart | 0.8 | 2.0 | 5.0 | 0.6 | 3.1 | 62.0 |
| collector_exit | 0.5 | 0.4 | 6.4 | 9.7 | 18.4 | 9.0 |
| collector_network | 60.1 | 3.0 | 3.0 | 97.3 | 101.0 | 4.0 |
| postgres_stop | 50.8 | 2.5 | 2.5 | 9.8 | 18.5 | 9.0 |
| config | 7.1 | 1.8 | 4.8 | 23.2 | 1.8 | 4.0 |
| persistence | 14.1 | 0.5 | 6.5 | 4.2 | 2.2 | 153.0 |

A maior recuperação de previsões foi 101,0 s em `collector_network`. A maior recuperação dos serviços healthy foi 31,9 s em `api_pause`. O p95 de 62 s após `worker_restart` e o de 153 s após `persistence` são medições dos primeiros ciclos de recuperação.

`stderr.txt` registou o progresso da preparação, os nove resultados `ok` e a indicação `kept` do executável; `execution.json` confirma a limpeza a seguir. `model_access_correction.json` documenta a alteração de 0600 para 0644 em cinco ficheiros no volume descartável e a verificação de legibilidade. A correção pertence ao arranque a frio, antes do primeiro cenário às 00:22:01 UTC. O stdout contém apenas caminhos para os relatórios. Os excertos guardados não datam a operação de permissões com precisão nem isolam o tempo que acrescentou ao arranque. Os cenários e as cargas posteriores de modelos passaram.

As falhas provocadas explicam os HTTP 401 de `auth`, o erro de ligação em `api_stop`, o `ReadTimeout` em `api_pause`, os dois erros de resolução de nome e recuos em `collector_network`, e os HTTP 503 e erros de BD em `postgres_stop`. Os excertos não mostram erros inesperados durante os cenários ou falhas de persistência. A configuração 0,40 foi aplicada e restaurada a 0,27; o período de falha medido para PostgreSQL foi 50,8 s perante os 45 s descritos no cenário.

## Persistência

Observações **1 404 → 1 467**, previsões **1 484 → 1 875**, alertas **3 → 3**. A integridade dos registos anteriores foi verificada para observações e previsões por igualdade da contagem, limite de IDs da mesma coorte e digest antes/depois. Para alertas a evidência é a igualdade da contagem. Os cinco SHA-256 dos artefactos foram verificados após `persistence`; o manifesto esperado e os cinco resultados OK estão nas evidências. As **391 previsões reais** após recuperação distribuíram-se por 38 (96), 73 (138) e 158 (157), todas com `eta-t12.1-20261214T124220Z+risk-t13.1-20261214T124242Z`, a versão carregada pelo worker de teste.

## Quota BODS e esclarecimento do relatório automático

A frase do relatório `resilience_20261216T003117Z.md` que descreve o coletor de teste como terceiro cliente com a mesma chave está desatualizada para esta execução. `execution.json` regista a paragem operacional às **00:18:09.068744 UTC**, o arranque do teste às **00:18:15.068872**, o coletor de teste quiescente às **00:31:46.749688** e a retoma operacional às **00:31:52.923493**, em 16/12. Intervalos sucessivos de **6.000128 s**, **811.680816 s** e **6.173805 s**. Pausa operacional total de **823.854749 s**. Os coletores de Compose foram coordenados sem sobreposição nos marcos registados. A ausência de consumidores externos baseou-se no congelamento comunicado pelo Ricardo e não foi verificada diretamente.

No ensaio de resiliência foram persistidos 23 payloads pelo coletor de teste, com intervalo mínimo de 22,841 s, zero intervalos abaixo de 5 s e dois erros de rede durante `collector_network`. Na validação operacional, o JSON identifica um coletor Compose, 3 458 ocorrências, 2,3980542533221434/min, intervalo mínimo 24,99899983406067 s, zero intervalos abaixo de 5 s e zero erros de coletor. Countdown estava inativo e o JSON contabilizou zero chamadas TfL. O âmbito é a evidência guardada, sem visibilidade de todas as tentativas ou de consumidores externos.

## Pós-verificação

Os snapshots históricos mostram API, worker e PostgreSQL com o mesmo ID, imagem, StartedAt e RestartCount. Para o coletor, ID e imagem permaneceram iguais e StartedAt mudou para `2026-12-16T00:31:52.799841603Z`. Os quatro serviços estavam healthy e todos os RestartCount eram 0. Thresholds 0,27/0,46. Após retoma foram registadas 304 previsões reais com os modelos finais (38: 45, 73: 102, 158: 157). O total instantâneo de `/health` baixou de 871 797 para 864 487 entre snapshots. São contagens operacionais pontuais de uma tabela com retenção configurada; os ficheiros não discriminam a variação das linhas retidas. A prova de integridade por coortes é do ambiente de teste.

Kubernetes preservou UID, réplicas ou fase dos nove recursos observados. Os recursos `iacd-test` foram removidos, a porta 8001 ficou livre e Git estava limpo. A verificação atual confirmou os mesmos IDs e StartedAt do pós-ensaio, quatro serviços healthy, worker ativo com os modelos finais, API 200 e thresholds 0,27/0,46, 2 533 previsões reais SQL em cinco minutos, Kubernetes equivalente no contexto `iacd-k8s`, zero recursos de teste, porta livre e Git limpo.

## Inventário e sanitização

| Caminho sob `t20/final/` | Tratamento | Proveniência |
|---|---|---|
| `README.md` | Síntese reconstruída | Evidências e verificações indicadas neste inventário |
| `resilience/complementar.sanitized.json` | Projeção sanitizada | complementar.json |
| `resilience/current_read_only.json` | Verificação nova de leitura | Docker, GET /health, SQL READ ONLY, Kubernetes iacd-k8s, ss, Git |
| `resilience/execution.json` | Cópia integral | execution.json |
| `resilience/exit_code.txt` | Cópia integral | exit_code.txt |
| `resilience/model_access_correction.sanitized.json` | Projeção sanitizada | model_access_correction.json |
| `resilience/observation_samples.summary.json` | Resumo agregado | observation_samples.json |
| `resilience/persistence_sql_before.json` | Cópia integral | persistence_sql_before.json |
| `resilience/postflight.sanitized.json` | Projeção sanitizada | postflight.json |
| `resilience/preflight.sanitized.json` | Projeção sanitizada | preflight.json |
| `resilience/preflight_reconfirmado.sanitized.json` | Projeção sanitizada | preflight_reconfirmado.json |
| `resilience/resilience_20261216T003117Z.sanitized.json` | Projeção sanitizada | resilience_20261216T003117Z.json |
| `resilience/resilience_logs.summary.json` | Seleção categorizada de linhas | resilience_20261216T003117Z_logs.txt |
| `resilience/stderr.summary.txt` | Excerto selecionado e nota reconstruída | stderr.txt, execution.json |
| `resilience/test_services_before_cleanup.sanitized.json` | Projeção sanitizada | test_services_before_cleanup.json |
| `validation/episodes_and_logs.summary.json` | Resumo e correlação temporal | validation_20261215T235520Z.json, validation_20261215T235520Z_logs.txt e pedido |
| `validation/validation_20261215T235520Z.sanitized.json` | Projeção sanitizada | validation_20261215T235520Z.json |

Projeções retêm campos selecionados e removem configurações completas e exemplos livres de mensagens. IDs Docker, IDs de imagens, UIDs Kubernetes e nomes de pods foram substituídos por pseudónimos consistentes. As coortes SQL preservam contagens, limites de IDs e digests para possibilitar a verificação. Os logs foram reconstruídos como categorias e referências de linha, sem IPs ou URLs. As observações foram agregadas por estado sem registos de veículos. Excluíram-se os Markdown originais, stdout redundante, logs brutos, amostras completas, ficheiros .env e backups, credenciais, modelos binários, bases de dados, dados raw, lock e scripts temporários.

O manifesto `SHA256SUMS_T20_final_20261216.txt` usa caminhos relativos a `reports/`. Para verificar a partir da raiz extraída, execute `cd reports` e depois `sha256sum -c SHA256SUMS_T20_final_20261216.txt`.
