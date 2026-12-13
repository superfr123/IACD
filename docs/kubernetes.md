# T19 — Deployment em Kubernetes

## 1. Objetivo

Disponibilizar uma alternativa ao deployment Docker Compose através de Kubernetes, reutilizando as imagens Docker, o esquema PostgreSQL e os mecanismos de inferência e recolha existentes.

O Docker Compose mantém-se como ambiente operacional e de validação da T20. O Kubernetes constitui uma implantação alternativa, com armazenamento independente e evidências próprias.

## 2. Decisões de arquitetura

- Utilização do Minikube com driver Docker e runtime containerd.
- Desenvolvimento e testes iniciais no PC, seguidos de deployment na VM do DEI.
- Cluster de um único node.
- Namespace dedicado: `iacd`.
- PostgreSQL 17 através de um StatefulSet.
- API, collector, worker e countdown através de Deployments.
- Comunicação interna através de Services Kubernetes.
- Configuração não sensível através de ConfigMaps.
- Credenciais através de Secrets, criados fora dos manifests versionados.
- Armazenamento persistente através de PersistentVolumeClaims.
- Uma réplica por serviço ativo, evitando duplicação da recolha e inferência.
- Countdown opcional, desativado por omissão.
- Bases de dados Compose e Kubernetes independentes, sem migração do histórico operacional.

## 3. Estrutura dos manifests

| Ficheiro | Finalidade |
|---|---|
| `infra/k8s/00-namespace.yaml` | Namespace dedicado |
| `infra/k8s/10-configmap.yaml` | Configuração externa |
| `infra/k8s/20-storage.yaml` | PVC partilhado |
| `infra/k8s/30-postgres.yaml` | StatefulSet e Service PostgreSQL |
| `infra/k8s/40-api.yaml` | Deployment e Service da API |
| `infra/k8s/50-collector.yaml` | Recolha BODS |
| `infra/k8s/60-worker.yaml` | Inferência ETA e risco |
| `infra/k8s/70-countdown.yaml` | Recolha Countdown opcional |

O esquema da base de dados é reutilizado a partir de `infra/postgres/schema.sql`, através de um ConfigMap criado durante o deployment.

## 4. Armazenamento

São utilizados dois volumes persistentes:

- `iacd-data`: 5 GiB solicitados, para modelos, histórico, estado do worker e dados partilhados.
- `postgres-data-postgres-0`: 10 GiB solicitados, para a base de dados PostgreSQL.

Ambos utilizam a StorageClass `standard` e o modo ReadWriteOnce.

O provisionamento hostPath do Minikube permite a partilha do volume entre pods do mesmo node. As capacidades solicitadas não constituem quotas físicas garantidas.

A persistência é independente do ciclo de vida dos pods, mas não da eliminação dos PVCs ou do cluster.

## 5. Segurança e configuração

Os containers principais da aplicação são executados com o utilizador não-root `app`, UID e GID 10001. O init container da API é a exceção: utiliza root apenas para preparar o volume.

O Deployment da API inclui um init container responsável pela preparação das permissões do volume partilhado.

São utilizados dois Secrets:

- `iacd-secrets`: POSTGRES_PASSWORD e INTERNAL_API_KEY.
- `iacd-bods`: BODS_API_KEY.

Os valores das credenciais não são versionados no Git. Os Secrets não substituem mecanismos de cifragem e controlo de acessos.

A API utiliza um Service ClusterIP, sem exposição externa direta. O acesso para demonstração é efetuado através de port-forward.

## 6. Health checks e recuperação

- PostgreSQL: startup e readiness probes através de `pg_isready`.
- API: readiness probe HTTP em `/health` e probes TCP para arranque e liveness.
- Collector, worker e countdown: readiness probes através do `healthcheck.py` existente.

As verificações dependentes de serviços externos não são utilizadas indiscriminadamente como liveness probes, para evitar reinícios desnecessários durante indisponibilidades temporárias.

É utilizada a estratégia Recreate nos Deployments para evitar sobreposição de réplicas durante atualizações.

## 7. Modelos de inferência

Os modelos ETA e risco, respetivos metadados e histórico são colocados em `/data/models`, no volume persistente partilhado.

A integridade dos artefactos é verificada através de SHA-256 antes e depois da transferência.

A instalação é realizada pela seguinte ordem:

1. Ficheiros joblib.
2. Histórico.
3. Metadados JSON dos modelos.

Esta ordem reduz o risco de o worker detetar um modelo incompleto. Numa atualização a quente, transferir primeiro para nomes temporários e publicar por rename no mesmo filesystem, deixando os metadados para o fim. Preservar a versão anterior e garantir que os dois modelos referenciam o mesmo histórico.

O mecanismo de atualização dos modelos é reutilizado da T17, sem necessidade de reconstruir as imagens. O hot reload foi validado na VM do DEI a 13/12/2026, através da troca dos modelos preliminares de 06/12 pelos modelos do ensaio de 13/12, sem reiniciar o worker (secção 11.5).

## 8. Procedimento de reprodução

### 8.1. Pré-requisitos e cluster

Executar a partir da raiz do repositório, com Docker, Minikube, kubectl e Python 3 disponíveis. No PC utilizar Docker Desktop com containers Linux; na VM utilizar Docker Engine. As versões testadas foram Minikube v1.39.0, Kubernetes v1.37.0, kubectl v1.36.1 e containerd 2.3.4. O código de referência para os testes é o commit `dd5f08c` (base `42997fa`).

No PC (PowerShell):

```powershell
$env:MINIKUBE_HOME = 'D:\.minikube'
minikube start --profile=iacd-k8s --driver=docker --container-runtime=containerd --kubernetes-version=v1.37.0 --cpus=4 --memory=6144 --nodes=1
```

Na VM do DEI (Bash), a partir de uma worktree independente do Compose:

```bash
mkdir -p /srv/iacd/k8s-state/.minikube
chmod 700 /srv/iacd/k8s-state
export MINIKUBE_HOME=/srv/iacd/k8s-state/.minikube
export KUBECONFIG=/srv/iacd/k8s-state/kubeconfig
umask 077
minikube start --profile=iacd-k8s --driver=docker --container-runtime=containerd --kubernetes-version=v1.37.0 --cpus=3 --memory=3072 --nodes=1
docker update --cpus=3 iacd-k8s
docker inspect iacd-k8s --format 'NanoCPUs={{.HostConfig.NanoCpus}} Memory={{.HostConfig.Memory}}'
```

O perfil da VM tem um limite externo de 3 vCPU (quota, não reserva exclusiva) e 3 GiB de RAM. Foi necessário aplicar `docker update` porque o driver Docker não tinha aplicado a quota de CPU pedida no arranque. O node reportava a capacidade do host ao scheduler; por isso não se deve confundir a capacidade anunciada pelo Kubernetes com os limites externos do container. Verificar os limites novamente após recriação do perfil. Não aplicar `docker update` aos containers Compose.

Comandos comuns (Bash ou PowerShell):

```sh
kubectl --context iacd-k8s get nodes
kubectl --context iacd-k8s get pods -A
kubectl --context iacd-k8s get storageclass
```

Aguardar o node Ready. Nas novas sessões SSH da VM, voltar a exportar `MINIKUBE_HOME` e `KUBECONFIG`. Utilizar sempre o contexto explícito `iacd-k8s` nos comandos da T19.

### 8.2. Imagens e configuração inicial

```sh
docker build -t iacd/api:t19 -f Api_service/Dockerfile .
docker build -t iacd/demo:t19 -f Demo/Dockerfile .
minikube -p iacd-k8s image load iacd/api:t19 --daemon
minikube -p iacd-k8s image load iacd/demo:t19 --daemon
minikube -p iacd-k8s image ls
kubectl --context iacd-k8s apply -f infra/k8s/00-namespace.yaml
kubectl --context iacd-k8s apply -f infra/k8s/10-configmap.yaml
kubectl --context iacd-k8s apply -f infra/k8s/20-storage.yaml
kubectl --context iacd-k8s -n iacd create configmap postgres-schema --from-file=01-schema.sql=infra/postgres/schema.sql --dry-run=client -o yaml | kubectl --context iacd-k8s apply -f -
```

As imagens da aplicação são carregadas no runtime do Minikube e os manifests utilizam `imagePullPolicy: Never`. Não é necessário publicar as imagens num registry. A imagem `postgres:17` tem de estar disponível para o cluster. O ConfigMap do esquema serve para inicializar uma base de dados nova; não aplica migrações a uma base de dados já existente.

### 8.3. Credenciais (apenas instalação nova)

Criar os dois Secrets antes de arrancar o PostgreSQL e a aplicação. O exemplo seguinte é um pequeno script Python para executar localmente, fora do repositório, num terminal interativo. Pede a chave BODS sem a mostrar e gera credenciais independentes para PostgreSQL e para a API interna. Os valores seguem por stdin para `kubectl`, sem serem incluídos nos argumentos ou em manifests versionados.

```python
import getpass
import json
import secrets
import subprocess

k = ["kubectl", "--context", "iacd-k8s", "-n", "iacd"]
existing = subprocess.check_output(k + ["get", "secrets", "-o", "json"], text=True)
names = {item["metadata"]["name"] for item in json.loads(existing)["items"]}
if names & {"iacd-secrets", "iacd-bods"}:
    raise SystemExit("Secrets existentes: nao substituir credenciais automaticamente.")
key = getpass.getpass("BODS_API_KEY: ").strip()
if not key:
    raise SystemExit("Chave BODS em falta.")
for name, values in (
    ("iacd-secrets", {"POSTGRES_PASSWORD": secrets.token_hex(32),
                      "INTERNAL_API_KEY": secrets.token_hex(32)}),
    ("iacd-bods", {"BODS_API_KEY": key}),
):
    obj = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name,
           "namespace": "iacd"}, "type": "Opaque", "stringData": values}
    subprocess.run(k + ["create", "-f", "-"], input=json.dumps(obj),
                   text=True, check=True)
```

```sh
kubectl --context iacd-k8s -n iacd get secrets
```

Não exportar os Secrets em YAML/JSON para as evidências. Em instalações existentes, conservar as credenciais; alterar um Secret não altera a password de uma base PostgreSQL já inicializada. As alterações de configuração por variáveis de ambiente requerem recriação controlada dos pods que as consomem.

### 8.4. PostgreSQL, API e volume de modelos

```sh
kubectl --context iacd-k8s apply -f infra/k8s/30-postgres.yaml
kubectl --context iacd-k8s -n iacd rollout status statefulset/postgres --timeout=300s
kubectl --context iacd-k8s -n iacd exec postgres-0 -- psql -U iacd -d iacd -c '\dt'
kubectl --context iacd-k8s apply -f infra/k8s/40-api.yaml
kubectl --context iacd-k8s -n iacd rollout status deployment/api --timeout=180s
kubectl --context iacd-k8s -n iacd get pvc
kubectl --context iacd-k8s -n iacd exec deployment/api -c api -- mkdir -p /data/models
```

Aguardar a API antes de copiar os modelos: o init container prepara as permissões de `/data`. Obter o nome do pod com `kubectl --context iacd-k8s -n iacd get pods -l app=api`. Extrair o bundle de modelos fornecido pela equipa numa pasta local, verificar o SHA-256 na origem e executar os comandos de cópia a partir dessa pasta (nomes relativos evitam a ambiguidade dos caminhos Windows com `:`). Substituir `NOME_POD_API` pelo nome obtido.

Exemplo com o bundle preliminar efetivamente testado (substituir os nomes para outros bundles):

```sh
kubectl --context iacd-k8s -n iacd cp eta_20261206T230123Z.joblib NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd cp risk_20261206T230110Z.joblib NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd cp history_20261206T2300Z.json NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd cp eta_20261206T230123Z.json NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd cp risk_20261206T230110Z.json NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd cp SHA256SUMS.txt NOME_POD_API:/data/models/ -c api
kubectl --context iacd-k8s -n iacd exec deployment/api -c api -- sh -ec 'cd /data/models && sha256sum -c SHA256SUMS.txt'
```

Estes comandos destinam-se à instalação inicial com o worker parado. A atualização a quente requer a publicação controlada dos artefactos, como descrito na secção 7. Os modelos não são versionados no Git.

### 8.5. Arranque controlado da recolha e inferência

Regressar à raiz do repositório e aplicar os restantes manifests:

```sh
kubectl --context iacd-k8s apply -f infra/k8s/50-collector.yaml
kubectl --context iacd-k8s apply -f infra/k8s/60-worker.yaml
kubectl --context iacd-k8s apply -f infra/k8s/70-countdown.yaml
kubectl --context iacd-k8s -n iacd scale deployment/collector --replicas=1
kubectl --context iacd-k8s -n iacd rollout status deployment/collector --timeout=300s
kubectl --context iacd-k8s -n iacd logs deployment/collector --tail=30
kubectl --context iacd-k8s -n iacd exec postgres-0 -- psql -U iacd -d iacd -c "SELECT line_ref, COUNT(*) FROM vehicle_observations GROUP BY line_ref ORDER BY line_ref;"
```

Apenas após confirmar observações nas linhas 38, 73 e 158:

```sh
kubectl --context iacd-k8s -n iacd scale deployment/worker --replicas=1
kubectl --context iacd-k8s -n iacd rollout status deployment/worker --timeout=180s
kubectl --context iacd-k8s -n iacd get pods
kubectl --context iacd-k8s -n iacd logs deployment/worker --tail=30
kubectl --context iacd-k8s -n iacd exec deployment/worker -- cat /data/worker_status.json
kubectl --context iacd-k8s -n iacd exec postgres-0 -- psql -U iacd -d iacd -c "SELECT line, model_version, COUNT(*), MAX(predicted_at) FROM predictions WHERE is_mock = 0 GROUP BY line, model_version ORDER BY line;"
```

O Countdown permanece com zero réplicas. Reaplicar os manifests dos collectors/worker repõe as réplicas em zero; escalar explicitamente quando for necessário. Não iniciar collectors adicionais durante a validação T20 sem coordenação da quota BODS.

### 8.6. Acesso à API e ao dashboard

No PC, para um cluster local:

```sh
kubectl --context iacd-k8s -n iacd port-forward --address=127.0.0.1 service/api 8082:8000
```

Abrir `http://localhost:8082` e `http://localhost:8082/health`.

Na VM, executar numa sessão SSH dedicada:

```bash
kubectl --context iacd-k8s -n iacd port-forward --address=127.0.0.1 service/api 8002:8000
```

No PC, abrir um túnel SSH (substituir `HOST_VM` pelo endereço da VM e `UTILIZADOR` pela conta autorizada):

```powershell
ssh -N -L 8080:127.0.0.1:8000 -L 8082:127.0.0.1:8002 UTILIZADOR@HOST_VM
```

O Compose fica acessível em `http://localhost:8080` e o Kubernetes em `http://localhost:8082`. O encerramento do túnel e do port-forward não termina os workloads. A eliminação do pod da API pode interromper o port-forward, que terá de ser iniciado novamente.

### 8.7. Suspensão segura

```sh
kubectl --context iacd-k8s -n iacd scale deployment/collector --replicas=0
kubectl --context iacd-k8s -n iacd scale deployment/worker --replicas=0
kubectl --context iacd-k8s -n iacd get deployments
kubectl --context iacd-k8s -n iacd get pods
kubectl --context iacd-k8s -n iacd get pvc
```

A API e o PostgreSQL podem permanecer ativos. Para suspender também o cluster, `minikube stop -p iacd-k8s` preserva o perfil; não usar `minikube delete`, eliminar PVCs ou executar `docker compose down -v` no ambiente operacional. Após voltar a arrancar, confirmar a disponibilidade dos volumes, imagens e limites de recursos.

## 9. Validação local — 12/12/2026

- PC: Minikube com 4 CPUs e 6 GiB de RAM, imagens `iacd/api:t19` e `iacd/demo:t19`.
- Node Ready, dois PVCs Bound, onze tabelas PostgreSQL, API `/health` operacional e modo mock desativado.
- Cinco ficheiros de modelos/histórico verificados por SHA-256; recolha real e previsões nas três linhas piloto.
- Dashboard funcional, recuperação de pods e persistência verificadas (secção 11).
- Collector e worker suspensos no final dos testes.

Evidências: `reports/t19/T19_01_*` a `T19_11_*`, incluindo os registos de recuperação e integridade.

## 10. Deployment na VM do DEI — 13/12/2026

O Compose operacional foi mantido na sua checkout independente. O Kubernetes foi instalado numa worktree separada (`/srv/iacd/k8s-work`) com armazenamento próprio. O Docker utiliza `/srv` na VM; não foi migrado o histórico da base de dados Compose para o Kubernetes.

- Cluster de um node, 3 vCPU de quota externa e 3 GiB de RAM.
- PostgreSQL 17.12, dois PVCs Bound e quatro pods ativos (API, PostgreSQL, collector e worker), com Countdown desativado.
- Modelos preliminares: `eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z`, com `history_20261206T2300Z.json`.
- Às 16:59 UTC foram verificadas 9 633 previsões reais: 2 161 (38), 4 107 (73), 3 365 (158).
- Dashboards equivalentes na apresentação, com valores independentes devido às diferenças de instantes de recolha e histórico.
- Evidências de deployment: `reports/t19/T19_12_*`.

### 10.1. Recursos e latência

Medição passiva com os dois ambientes ativos. `vmstat 5 61` (60 intervalos de 5 s, excluindo a primeira amostra histórica), 30 amostras de `docker stats --no-stream` entre 17:05:18 e 17:11:08 UTC, e contadores cgroup. Não foi realizado um teste de carga máxima.

| Indicador | Resultado |
|---|---:|
| CPU média do Minikube nas 30 amostras | 13,49% Docker (~0,135 vCPU) |
| CPU máxima amostrada | 49,85% Docker (~0,50 vCPU) |
| CPU máxima face à quota de 3 vCPU | 16,62% |
| RAM máxima amostrada do Minikube | 1,107 GiB / 3 GiB |
| CPU idle da VM | 78–94% |
| I/O wait e CPU steal | 0% nas amostras |
| Swap in/out | 0 nas amostras |
| Throttling do Minikube no final | 0 / 25 624 períodos |
| Eventos OOM/OOM kill do Minikube no final | 0 / 0 |
| RAM disponível na VM após os testes | 5,2 GiB |
| Espaço disponível em `/srv` após os testes | 53 GiB |

A CPU do Docker é expressa em unidades de um CPU lógico (100%). Os valores de `docker stats --no-stream` são amostras, não uma medição contínua dos picos. Os contadores cgroup são acumulados. Não se detetou saturação nas condições observadas; mantiveram-se os limites de 3 vCPU e 3 GiB.

Latência `predicted_at - fetched_at`, por linha de previsão real, no intervalo 17:05:18–17:11:09 UTC:

| Métrica | Compose | Kubernetes |
|---|---:|---:|
| Previsões | 4 277 | 4 040 |
| Média | 7,62 s | 5,28 s |
| p50 | 9,55 s | 3,18 s |
| p95 | 9,79 s | 8,13 s |
| Máximo | 9,79 s | 8,13 s |
| Dentro de 0–30 s | 100% | 100% |

Consulta sobre `predictions`, excluindo `is_mock != 0` e `fetched_at IS NULL`. Esta comparação é observacional: os ciclos não estão sincronizados e as bases de dados são diferentes. Não demonstra superioridade intrínseca de um orquestrador, não mede a idade total do GPS e não substitui a validação formal T20 (por relatório GPS, em vez de por previsão).

Evidências: `reports/t19/T19_13_vm_*` e `T19_18_vm_resources_final.txt`.

## 11. Recuperação e persistência

Os testes eliminam individualmente pods Kubernetes, não Deployments, StatefulSets ou PVCs. O tempo medido inclui o comando de eliminação e a espera pela disponibilidade do substituto; não equivale à duração exata de indisponibilidade da aplicação.

| Cenário | PC (12/12) | VM (13/12) |
|---|---:|---:|
| Recriação da API | 6,455 s | 5,508 s |
| Recriação do worker | 31,662 s | 30,530 s |
| Recriação do PostgreSQL | 7,857 s | 6,335 s |
| Integridade do conjunto fixo de previsões | 8 116 registos | 25 506 registos |
| Integridade dos modelos | 5/5 SHA-256 | 5/5 SHA-256 |

### 11.1. API

Na VM, o pod foi substituído automaticamente; `/health` voltou a responder `ok` com 21 583 previsões. Foram depois observadas 1 185 novas previsões posteriores a 17:17:56 UTC, nas três linhas. O Compose manteve os timestamps de arranque e os contadores de reinícios.

### 11.2. Worker

Na VM, o novo worker carregou o mesmo par ETA/risco e histórico. A contagem aumentou de 23 499 para 24 878 entre as consultas. O primeiro ciclo após recriação publicou 553 previsões com p95 de 72 s, incluindo observações anteriores; no quarto ciclo, o p95 regressou a 7 s (157 previsões). O PC também apresentou um pico transitório após recriação. Esta exceção ao objetivo de 30 s deve ser registada, não omitida. Os tempos medidos não garantem processamento exactly-once nem ausência de duplicados.

### 11.3. PostgreSQL

Na VM, o StatefulSet recriou `postgres-0` com UID diferente, mantendo ambos os PVCs. O conjunto fixo de previsões com `id <= 25506` manteve a contagem e o checksum MD5 ordenado por ID:

```text
25506|b23806ae04e65aa4467940c6398fbfb3
```

O PostgreSQL reutilizou a base existente (sem inicialização). O worker detetou `AdminShutdown` e voltou ao estado `running` no ciclo seguinte. Foram observadas 446 novas previsões posteriores a 17:23:46 UTC, nas três linhas. O collector apresentou a mesma exceção de ligação às 17:23:53, aplicou backoff de 50 s e retomou a recolha às 17:24:43, regressando ao intervalo de 25 s. Não foram encontrados erros HTTP 429 nos logs analisados.

### 11.4. Modelos

Depois das recriações dos pods, os cinco ficheiros no PVC partilhado mantiveram os hashes SHA-256 válidos. O carregamento pelo novo worker também foi confirmado. A validação do hot reload de uma nova versão é distinta deste teste de persistência e encontra-se documentada na secção 11.5.

Evidências locais: `T19_08_*`–`T19_11_*`; evidências VM: `T19_14_*`–`T19_17_*` e `T19_18_vm_collector_recovery.txt`, em `reports/t19/`.

### 11.5. Hot reload dos modelos na VM

Teste realizado a 13/12/2026 com uma segunda versão dos modelos de produção, proveniente do ensaio de treino final.

O worker foi iniciado com os modelos de 06/12 e produziu previsões reais antes da atualização. Os novos artefactos foram transferidos para uma pasta temporária no PVC, com verificação SHA-256, e publicados por rename, disponibilizando os ficheiros joblib e o histórico antes dos metadados JSON.

| Métrica | Resultado |
|---|---|
| Disponibilização dos novos modelos (UTC) | 21:52:49 |
| Troca automática dos modelos (UTC) | 21:53:35 |
| Tempo até à troca | 46 s |
| Intervalo de verificação do worker | 60 s |
| Primeira previsão com os novos modelos (UTC) | 21:53:45 |
| Reinícios do worker | 0 |
| UID e ID do contentor | Inalterados |
| Integridade dos novos artefactos | 5/5 |

Versão anterior:

`eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z`

Nova versão:

`eta-t12.1-20261213T194030Z+risk-t13.1-20261213T194036Z`

Novo histórico: `history_20261213T1937Z.json`.

O log do worker confirmou explicitamente a troca através da mensagem `models switched to`.

#### Previsões reais durante o teste

| Linha | Modelos de 06/12 | Modelos de 13/12 |
|---|---:|---:|
| 38 | 282 | 95 |
| 73 | 377 | 157 |
| 158 | 316 | 112 |
| Total | 975 | 364 |

As contagens foram obtidas por consulta ao PostgreSQL, filtrando previsões não fictícias e posteriores ao arranque do worker. As janelas temporais são diferentes e não constituem uma comparação de desempenho dos modelos.

Após a troca, o endpoint `/health` manteve o estado `ok`, com 31 861 previsões armazenadas no Kubernetes.

Não foram identificados erros HTTP 429 nos logs do collector Kubernetes analisados. O collector e o worker foram novamente suspensos após o teste.

Os quatro contentores Compose mantiveram os timestamps de arranque e zero reinícios. O ambiente operacional conservou os modelos e thresholds anteriores.

O teste valida a atualização automática dos artefactos sem reiniciar o pod ou o contentor. Os modelos utilizados são de ensaio, não os modelos finais da entrega.

Evidências: `reports/t19/T19_20_*`.

## 12. Coexistência e estado final

A comparação dos quatro containers Compose antes e após os testes não apresentou diferenças nos timestamps de arranque e contadores de reinícios. Ambos os endpoints `/health` estavam operacionais: 625 714 previsões no Compose e 26 446 no Kubernetes, no momento da verificação final da coexistência. Isto não constitui uma garantia de disponibilidade ininterrupta de cada pedido durante todo o período.

O matcher persistiu 43 731 registos no Compose e 2 045 no Kubernetes, distribuídos pelas três linhas. A tabela `observed_arrivals` estava vazia em ambos: o worker calcula os eventos com `arrivals.trip_events()` em memória; a escrita dessa tabela pertence ao processamento histórico separado (`arrivals.build()`). Não foi necessário reconstruí-la no runtime operacional.

Com dois collectors a cada 25 s, a cadência média combinada teórica é 4,8 pedidos/minuto, mas isto não garante o espaçamento mínimo entre pedidos. Não foram observados HTTP 429; a verificação de quotas da T20 continua separada. No final dos testes, o collector e o worker Kubernetes foram reduzidos para zero réplicas. A API e o PostgreSQL Kubernetes permaneceram Running e os PVCs Bound. O Compose manteve os quatro serviços saudáveis e a recolha contínua.

Evidências: `reports/t19/T19_18_*` e `T19_19_*`.

## 13. Limitações e trabalho restante

- Cluster de um node: recuperação de pods, não alta disponibilidade perante perda do node ou do disco; PVC não substitui backup.
- As capacidades solicitadas em hostPath não constituem quotas físicas. As reservas e limites de recursos devem ser revistos caso se altere a carga.
- Não foi realizado um benchmark de capacidade máxima, nem uma comparação controlada com observações idênticas. A latência pode aumentar transitoriamente após falhas, como demonstrado no teste do worker.
- Os testes foram realizados com modelos preliminares e modelos de ensaio. O mecanismo de hot reload foi validado com sucesso em Kubernetes. A instalação dos modelos finais e a confirmação dos thresholds finais no Compose operacional pertencem à integração final T17/T20.
- O Compose mantém-se como deployment operacional para a validação T20; não se deve manter o collector Kubernetes ativo durante os ensaios finais T20.
- A implementação e os testes técnicos da T19 estão concluídos. O PR #21 aguarda revisão e integração na main.
