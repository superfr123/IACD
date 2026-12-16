# T23 — Guião da demonstração e da defesa (18/12/2026)

Guião para a defesa de 18/12/2026. Ainda não sabemos se há apresentação ou só perguntas, por isso o guião serve para os dois casos:

- **Com apresentação:** secções 2 a 4, cerca de 15 min, com a demonstração ao vivo na VM do DEI.
- **Só perguntas:** secção 6 (banco de perguntas). A demonstração fica aberta e pronta (secção 1); quando uma pergunta pedir, dizemos «podemos mostrar» e seguimos o passo correspondente da secção 3.

Em qualquer dos casos há um plano B gravado (secção 5) para o caso de a VPN ou a VM falharem.

## 0. Papéis

| Quem | Fala sobre | Tarefas |
| :--- | :--- | :--- |
| **Francisco** | Recolha, PostgreSQL, Compose, Kubernetes, latência e resiliência | T01, T04, T05, T09, T15, T17, T19, T20 |
| **Ricardo** | Contrato de dados, matching, chegadas observadas, features, modelos, backtest, drift | T02, T06, T07, T11, T12, T13, T18, T22 |
| **João** | Arquitetura, API, alertas, dashboard, workbook | T03, T08, T14, T16, T21, T24 |

- **Quem controla o ecrã:** Francisco (é quem tem o acesso à VM). Os outros pedem-lhe o passo seguinte pelo número da secção 3.
- Uma pergunta sobre a parte de outro: quem a recebe responde em uma frase e passa («o Ricardo explica o modelo»).

## 1. Preparação

### 1.1 Na véspera (17/12)

- [ ] Gravar o vídeo de plano B (secção 5.2).
- [ ] Ensaio completo com os três (secção 7).
- [x] Francisco: bateria final de resiliência (T20) e números na secção 4 (linha «Resiliência»).
- [ ] Confirmar na VM: Compose com os quatro serviços saudáveis; Kubernetes com a API e o PostgreSQL `Running` (o collector e o worker Kubernetes ficam a 0 réplicas, `kubernetes.md` §12).
- [ ] Francisco: implantar o dashboard sem o cartão «Meteorologia» na VM, depois da bateria de resiliência (secção 8).

### 1.2 Trinta minutos antes

1. VPN do DEI ligada.
2. Na VM, numa sessão SSH dedicada, o port-forward do Kubernetes (`kubernetes.md` §8.6):

   ```bash
   export MINIKUBE_HOME=/srv/iacd/k8s-state/.minikube
   export KUBECONFIG=/srv/iacd/k8s-state/kubeconfig
   kubectl --context iacd-k8s -n iacd port-forward --address=127.0.0.1 service/api 8002:8000
   ```

3. No PC, o túnel (substituir `UTILIZADOR` e `HOST_VM`; nunca mostrar o endereço nem a palavra-passe no ecrã):

   ```powershell
   ssh -N -L 8080:127.0.0.1:8000 -L 8082:127.0.0.1:8002 UTILIZADOR@HOST_VM
   ```

4. Verificações (PowerShell; `curl.exe`, não o `curl` do PowerShell):

   ```powershell
   curl.exe -s http://localhost:8080/health
   curl.exe -s http://localhost:8082/health
   ```

   - Compose: `"status":"ok"`, `"mock_mode":false`, `"alert_thresholds":{"medium":0.27,"high":0.46}`, `predictions` a crescer entre duas chamadas.
   - Kubernetes: `"status":"ok"`.
   - Se o Compose falhar aqui: passar ao plano B já (secção 5.1).
5. Abrir em separadores:
   - o dashboard, `http://localhost:8080`;
   - `http://localhost:8080/alerts?status=all&limit=20` (há sempre alertas no histórico, mesmo numa hora calma);
   - `reports/backtest_20261214T220555Z.md` e `docs/relatorio_ml.md` §0;
   - o vídeo do plano B, pausado no início;
   - um terminal SSH na VM, na pasta do Compose operacional, e outro com as variáveis do Kubernetes (passo 2).
6. Fechar notificações, e-mail e chats. Nada de `.env`, chaves ou endereços da VM à vista.

## 2. Apresentação (cerca de 15 min)

| Min | Quem | Diz | Mostra |
| ---: | :--- | :--- | :--- |
| 0–1 | João | O problema: prever a chegada dos autocarros e o risco de atraso nos próximos 15 min, nas linhas 38, 73 e 158 de Londres, com GPS em direto (BODS) e a TfL (paragens, percursos, Countdown, disrupções) | Diapositivo 1 |
| 1–3 | Francisco | O fluxo: coletor → PostgreSQL → worker (matching, features, inferência a cada 10 s) → API → dashboard. Implantação em Docker Compose na VM do DEI; Kubernetes (Minikube) como alternativa validada | Diapositivo 2 |
| 3–8 | João + Ricardo | Demonstração ao vivo (secção 3.1 a 3.3) | Dashboard e terminal |
| 8–12 | Ricardo | Dados e modelos: chegadas observadas como verdade, divisão cronológica, resultados contra o Countdown e contra as regras simples, alertas | Diapositivos 3–5 |
| 12–14 | Francisco | Latência final (NFR-01) e uma falha ao vivo (secção 3.4) | Diapositivo 6 e terminal |
| 14–15 | Ricardo | Limitações e o que faríamos a seguir | Diapositivo 7 |

**Diapositivos (se houver apresentação; no máximo 7):**
1. Problema, linhas piloto, fontes de dados.
2. Arquitetura (o diagrama VIEW-PROC/VIEW-DEP do workbook) com Compose e Kubernetes.
3. Dados: 174,6 h, 342 156 relatos, 14 lacunas (cerca de 33,4 h) e as causas; snapshot congelado a 14/12 00:17 UTC.
4. ETA: MAE 102,8 s contra 110,9 s do Countdown, por horizonte (`relatorio_ml.md` §6.1).
5. Risco e alertas: ROC AUC 0,798; no limiar 0,27, recall 85%, antecedência mediana 828 s, 0,85 alertas falsos por hora.
6. Latência e resiliência: p95 10,4 s (meta ≤ 30 s), 99,7% dos relatos ≤ 30 s; recuperação após falhas.
7. Limitações e próximos passos (secção 6.6).

## 3. Demonstração ao vivo

### 3.1 O dashboard (João, cerca de 2 min)

Percorrer de cima para baixo:

- **Estado por linha:** por linha, autocarros ativos, previsões, risco médio e máximo, alertas altos e médios.
- **Autocarros em direto:** dados reais do coletor, não fictícios (o aviso «Dados FICTÍCIOS» não aparece porque `mock_mode` é `false`).
- **Próxima paragem de cada autocarro:** ETA, risco, número de paragens previstas, versão do modelo (`eta-t12.1-20261214T124220Z+risk-t13.1-20261214T124242Z`), idade da previsão.
- **Alertas ativos:** um por autocarro, com o nível (médio a partir de 0,27, alto a partir de 0,46) e os motivos.

Frase a dizer: «Cada previsão chega aqui em cerca de 7 s depois de o coletor ir buscar o relato ao BODS (p50 6,7 s, p95 10,4 s).»

Se não houver alertas abertos (hora calma), abrir o separador `/alerts?status=all` e mostrar os últimos fechados e expirados.

### 3.2 Um autocarro do princípio ao fim (Ricardo, cerca de 2 min)

Escolher um autocarro com alerta. Em `/alerts`:

- `risk` (por exemplo 0,31) e `level`;
- `reasons`, por exemplo «Risco de atraso estimado 31%», «Velocidade média baixa (6,2 km/h)», «Atraso no segmento de 95 s», «Intervalo entre autocarros 1,8x o habitual»;
- os motivos explicam o alerta mas nunca o criam: quem abre o alerta é o risco do modelo (`servico_inferencia.md` §7).

Depois as previsões desse autocarro:

```powershell
curl.exe -s "http://localhost:8080/predictions/latest?line=38"
```

Apontar num registo: `observation_id` (o relato GPS que a originou), `recorded_at` e `fetched_at`, `eta_seconds` por paragem à frente, `delay_risk`, `model_version`. Dizer: «O ETA é para cada paragem até 30 min à frente; o risco é do autocarro, igual para todas as paragens desse relato.»

**Não prometer comparação com o Countdown ao vivo:** o Countdown não corre na VM. A comparação está no backtest (secção 4).

### 3.3 Os logs (Francisco, cerca de 1 min)

Na VM, na pasta do Compose operacional (só leitura):

```bash
docker compose ps
docker compose logs --tail 15 worker
```

Apontar: um ciclo a cada 10 s, relatos e previsões enviadas, `post_ok`, a latência do ciclo. `docker compose ps`: os quatro serviços `healthy`, sem reinícios.

### 3.4 Uma falha ao vivo (Francisco, cerca de 2 min)

**Só no Kubernetes, nunca no Compose operacional.** O Compose é a implantação de entrega; o Kubernetes está isolado (outra worktree, outros volumes).

```bash
kubectl --context iacd-k8s -n iacd get pods
kubectl --context iacd-k8s -n iacd delete pod -l app=api
kubectl --context iacd-k8s -n iacd get pods -w
```

- O Deployment cria um pod novo; na VM, a 13/12, ficou pronto em 5,5 s (`kubernetes.md` §11).
- Parar o `-w` (Ctrl+C), voltar a abrir o port-forward (a eliminação do pod corta-o, secção 1.2 passo 2) e mostrar `http://localhost:8082/health` com `"status":"ok"` e a mesma contagem de previsões: os dados estão no PostgreSQL, num PVC.
- Dizer o que já foi testado sem o mostrar: recriação do worker (30,5 s) e do PostgreSQL (6,3 s, contagem e checksum das previsões iguais), hot reload dos modelos sem reinício (46 s no Kubernetes, 55,6 s no Compose a 14/12), e no Compose os cenários do `resilience.py` (API parada e congelada, reinícios, rede, base bloqueada, persistência, configuração, autenticação; `validacao.md` §3 e §7.2).

Se o pod não voltar em 60 s: «isto é o plano B», passar ao vídeo (secção 5) no minuto da falha, e mostrar `reports/t19/`.

## 4. Números para citar

Todos do snapshot congelado (14/12 00:17 UTC, SHA-256 `3d95e2d7…`) ou da VM com os modelos finais.

| Tema | Número | Fonte |
| :--- | :--- | :--- |
| Dados | 174,6 h, 342 156 relatos, 14 lacunas > 120 s (cerca de 33,4 h); 96,3% das passagens emparelháveis com o Countdown | `reports/coverage_20261214T220441Z.md` |
| Intervalo dos relatos (ASM-01) | mediana 49 s, p90 74 s (o workbook supunha cerca de 30 s) | `relatorio_ml.md` §2 |
| Divisão | treino até 11/12 03:00 UTC; teste 11/12 03:00 → 14/12 00:13 (cerca de ¾ fim de semana) | `relatorio_ml.md` §0 |
| ETA | MAE 102,8 s contra 110,9 s do Countdown, diferença −8,1 s (IC 95% [−10,2; −5,8]); medianas + à frente 109,5 s. Ganha em todos os horizontes menos 15–20 min (empate); perde ao fim de semana de madrugada e de manhã | `reports/backtest_20261214T220555Z.md` |
| Risco | ROC AUC 0,798; subestima entre 0,2 e 0,7; eventos 27,5% no treino, 27,1% no teste | backtest; `reports/drift_20261214T221315Z.md` |
| Alertas (limiar 0,27) | recall 85%, antecedência mediana 828 s, 0,85 alertas falsos por hora, FPR por relato 24% | backtest |
| Drift | só `day_type` muda (PSI 2,38: o teste é sobretudo fim de semana); rótulos estáveis | drift |
| Latência (NFR-01), VM, modelos finais | p50 6,7 s, p95 10,4 s, p99 10,9 s; 99,69% dos relatos ≤ 30 s; 57 692 relatos em quase 24 h; 868 747 previsões no JSON; worker sem reinícios | T20 final (15/12) |
| Cobertura live | 94,5% dos autocarros ativos com previsão (309/327, 12 amostras) | T20 final |
| Kubernetes | recriação: API 5,5 s, worker 30,5 s, PostgreSQL 6,3 s; hot reload 46 s | `kubernetes.md` §11 |
| Resiliência | VM, 16/12, PostgreSQL 17 e modelos finais. 9/9 aprovados. Recuperação máxima de previsões em 101,0 s e dos serviços em 31,9 s | `validacao.md` §7 |

## 5. Plano B

### 5.1 Quando passar ao plano B

- Na verificação da secção 1.2, o `/health` do Compose não responde ou o dashboard não tem previsões frescas.
- Durante a demonstração, um passo fica parado mais de 1 min.

Quem decide: Francisco. Frase: «A VM está no DEI e chegamos lá pela VPN; para não perdermos tempo mostramos a gravação de ontem, feita na mesma implantação.»

### 5.2 Gravação (17/12)

Gravar com a Ferramenta de Recorte do Windows (Win+Shift+R), em ecrã inteiro, numa hora de ponta (17:00–19:00 de Londres) para haver alertas. Guardar em `C:\IACD_data\demo\` (fora do Git: é grande) e numa pen. Cerca de 5 min, sem som (falamos por cima):

1. `/health` do Compose (thresholds 0,27 / 0,46, `mock_mode` falso); repetir 30 s depois para a contagem crescer.
2. O dashboard de cima para baixo (secção 3.1), com o relógio do sistema visível.
3. Um alerta aberto e os motivos; as previsões do mesmo autocarro (secção 3.2).
4. `docker compose ps` e `docker compose logs --tail 15 worker` (secção 3.3).
5. A falha no Kubernetes (secção 3.4), do `delete` ao `/health` outra vez `ok`.

Antes de gravar: esconder o prompt com `utilizador@endereço` (por exemplo `PS1='$ '`), não abrir o `.env`, não mostrar o comando `ssh`.

Também capturas de ecrã de cada passo, para o caso de o vídeo não abrir.

### 5.3 Se tudo falhar

As evidências estão no repositório: `reports/backtest_*`, `coverage_*`, `drift_*`, `reports/t19/` (111 ficheiros do Kubernetes), `docs/validacao.md` §7, `docs/kubernetes.md` §10–§12.

## 6. Banco de perguntas

Respostas curtas; a primeira frase chega. Entre parêntesis, quem responde e onde está o detalhe.

### 6.1 Dados

- **De onde vêm os dados?** GPS do BODS (SIRI-VM), a cada 25 s; da TfL as sequências de paragens, os percursos, o Countdown e as disrupções. (Francisco; README §6)
- **Quanto tempo de dados?** Uma semana: de 06/12 17:38 a 14/12 00:14 UTC, congelada num snapshot com SHA-256. (Ricardo; `cobertura_dados.md`)
- **Porque há lacunas?** Duas noites com o portátil desligado (cerca de 14,8 h), carregador e Wi-Fi; estão todas listadas com a causa. (Ricardo; `cobertura_dados.md` §4)
- **O que é a «verdade» do ETA?** A passagem observada pelo GPS em cada paragem, interpolada entre dois relatos. Não o Countdown, que é outra previsão. (Ricardo; `relatorio_ml.md` §10)
- **Qual a incerteza dessa verdade?** Os relatos chegam a cada 49 s (mediana); só se interpola entre relatos até 180 s de distância, depois de tirar os pontos fora da rota, os recuos e os saltos acima de 80 km/h. (Ricardo; `data_contract.md`)
- **Porque é que o atraso não é face ao horário?** O BODS não dá horário por paragem e estas linhas são geridas por intervalos. Atraso = mais lento do que o habitual. (Ricardo)

### 6.2 Modelos

- **Que modelos?** Gradient boosting do scikit-learn (`HistGradientBoosting`, a família do LightGBM): regressão para o ETA, classificação calibrada para o risco. (Ricardo; `modelos.md` §1.4 e §2.4)
- **Porque não uma rede neuronal?** Dados tabulares com valores em falta, uma semana de histórico, treino em minutos e explicação por importância das features. (Ricardo)
- **Como evitaram fuga de dados?** Divisão cronológica, amostras a atravessar o corte descartadas, medianas só do treino e sem o dia da própria amostra, verificação de que nenhuma feature é posterior ao relato. (Ricardo)
- **O modelo é melhor do que o Countdown?** Sim no teste: 102,8 s contra 110,9 s, IC 95% da diferença [−10,2; −5,8]. Empata a 15–20 min. (Ricardo)
- **E melhor do que uma regra simples?** Erra menos 6,7 s do que medianas + à frente no total e 16 s a 20–30 min; ao fim de semana de madrugada a regra ganha. Dizemo-lo. (Ricardo; `relatorio_ml.md` §6.1)
- **Porque o limiar 0,27 e não 0,5?** O modelo subestima entre 0,2 e 0,7 no teste; 0,27 dá recall 85% com 0,85 alertas falsos por hora. (Ricardo; §6.3)
- **Porque 15 min?** É o limite inferior do pedido; com 30 min mais janelas acabavam no fim da rota e o erro do ETA cresce depressa depois dos 15. (Ricardo)
- **O modelo em produção é o avaliado?** É o mesmo pipeline treinado em todos os dados (incluindo o teste), para ver o fim de semana; o avaliado ficou com o teste de fora. (Ricardo; `modelos.md` §1.7)
- **E se o comportamento mudar?** O `drift.py` mede-o; falta registar o erro em produção de forma contínua. (Ricardo; §7.4)

### 6.3 Arquitetura e infraestrutura

- **Porque PostgreSQL?** Transações e escrita concorrente de vários contentores (coletor, worker, API) sem partilhar ficheiros SQLite. O SQLite ficou para os snapshots de treino. (Francisco; `persistencia.md`)
- **Porque Compose e Kubernetes?** Compose é a implantação de entrega; Kubernetes (Minikube, um nó) foi validado como alternativa: probes, PVCs, Secrets, recuperação de pods. Um nó não é alta disponibilidade. (Francisco; `kubernetes.md` §13)
- **Como entram modelos novos?** Copia-se o par para o volume; o worker vê a pasta a cada 60 s e troca sem reiniciar. (Francisco; `servico_inferencia.md` §4)
- **Porque não Spark?** 342 mil relatos por semana cabem num PostgreSQL e o treino demora minutos; Spark só acrescentava operação. (Francisco)
- **Onde estão os segredos?** Em `.env` fora do Git e em Secrets no Kubernetes. A chave BODS esteve em commits antigos: é uma limitação declarada e a chave é rodada depois da entrega. (Francisco; `validacao.md` §6 e §8)

### 6.4 API, alertas e dashboard

- **Como nasce um alerta?** O risco do modelo passa 0,27 (alto a 0,46); um alerta por autocarro, com histerese de 0,05 e expiração a 300 s sem atualização. (João; `servico_inferencia.md` §7)
- **De onde vêm os motivos?** Das três features do próprio relato: velocidade, atraso no segmento, rácio de headway. Explicam, não criam o alerta. (João)
- **A API é protegida?** As escritas exigem `X-API-Key` (`INTERNAL_API_KEY`, confirmada na VM); as leituras são públicas, e na VM só se chega à API pela VPN do DEI. (João)
- **E a meteorologia?** Saiu do âmbito a 07/12 e não entra nos modelos; o cartão foi retirado do dashboard no repositório a 16/12 (§8). O `/weather` continua na API, opcional e sem chave no Compose. (João)
- **Licenças?** Atribuição TfL, OS e OGL no dashboard (NFR-05). (João; `validacao.md` §5)

### 6.5 Validação

- **Como mediram a latência?** Do primeiro fetch do relato até à previsão gravada na API: p95 10,4 s na VM com os modelos finais, 99,69% ≤ 30 s. (Francisco)
- **Porque é que a idade das previsões chega a 50 s ou mais?** Do GPS à previsão soma-se o atraso do próprio BODS e o intervalo dos relatos (49 s). A meta NFR-01 conta do fetch. (Francisco)
- **Há picos acima de 30 s?** Na medição operacional, 180 relatos excederam 30 s em 13 episódios de causa indeterminada. No ensaio de falhas, o p95 do primeiro ciclo foi 62 s após o reinício do worker e 153 s após a prova de persistência. (Francisco, `validacao.md` §7.0)
- **Que falhas testaram?** API parada e congelada, reinícios, rede do coletor, paragem do PostgreSQL, persistência, configuração, autenticação; e no Kubernetes a recriação de pods. (Francisco)

### 6.6 Limitações e próximos passos

- Uma semana de dados, sobretudo fim de semana no teste; mais semanas e retreino periódico.
- Calibração do risco por tipo de dia; monitorização do erro em produção.
- Um nó só (VM, Minikube): sem alta disponibilidade.
- Sem horário por paragem: o «atraso» é relativo ao habitual.
- Chave BODS no histórico do Git: rodar depois da entrega.

## 7. Ensaio (17/12)

- [ ] Uma passagem completa da secção 2 com cronómetro; cortar se passar de 15 min.
- [ ] A falha da secção 3.4 feita a sério no Kubernetes, uma vez.
- [ ] A troca para o plano B (secção 5.1) feita uma vez, a meio da demonstração.
- [ ] Ronda de perguntas: cada um faz cinco perguntas da secção 6 a outro, à sorte; quem não souber responder em 20 s anota e revê.
- [ ] Rever os números da secção 4 contra os relatórios (ninguém improvisa números).

## 8. Pendentes antes de 18/12

- ~~`relatorio_ml.md` §0 (latência) e `validacao.md` §7 com os números finais da T20~~: feito no PR #25.
- Cartão «Meteorologia»: retirado do dashboard no repositório (16/12). Na VM só muda depois de reconstruir a imagem da API (`docker compose up -d --build api`: a API reinicia em segundos, o worker perde um ciclo). Fazer depois da bateria de resiliência, com acordo do Francisco; até lá o cartão mostra «Desativada» e a resposta da secção 6.4 serve.
- Perguntar ao docente se há apresentação ou só perguntas, e quanto tempo.
