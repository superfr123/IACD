# T17 — Integração definitiva dos modelos e thresholds

A integração foi realizada em 14/12/2026 na VM Linux `ubuntu22`, projeto Compose `iacd`, commit `620c5c7a8de9c5b67c23dae4aee4fc5e3722403b`. O objetivo foi carregar os modelos finais e aplicar os thresholds aprovados, preservando o worker, o collector e o PostgreSQL.

- Versão anterior `eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z`.
- Versão final `eta-t12.1-20261214T124220Z+risk-t13.1-20261214T124242Z`.
- SHA-256 do ZIP `b0f4b03a72ca44e3ab1cfdef89e86c470489ded0371a18d374889cc049b2aa09`. Os cinco artefactos passaram a verificação no staging e na pasta ativa.
- O treino usou Python 3.14.7 e o worker Python 3.14.11. O teste de carregamento no worker confirmou o par final com scikit-learn 1.9.1, joblib 1.6.0, numpy 2.5.4 e pandas 3.0.5.
- Hot reload em 55,639 s. O JSON inclui a linha de log exata. Foram registadas novas previsões reais nas linhas 38, 73 e 158.
- A API foi o único contentor recriado. Os quatro serviços terminaram healthy e `/health` mostrou `medium=0.27` e `high=0.46`. Os IDs, `StartedAt` e `RestartCount` dos restantes serviços foram preservados.
- O Kubernetes manteve collector, worker e Countdown suspensos. A API e o PostgreSQL continuaram prontos e os PVCs permaneceram `Bound`.
- Estabilização em **14/12/2026 às 13:35:21.802 UTC**. A janela completa de 24 h para a T20 começa a estar disponível em 15/12/2026 às 13:35:22 UTC.

## Evidências

- `baseline.json` — Estado anterior, runtime e hashes dos modelos preliminares.
- `staged.json` — Hash do ZIP, cinco hashes dos artefactos e carregamento no runtime.
- `before_publication.json` — MAX(id) e contagens antes da publicação.
- `published.json` — Instante, seleção e hashes no volume após publicação.
- `hot_reload.json` — Linha de log da troca, duração, versões e novas previsões SQL.
- `archive.json` — Hashes dos modelos preliminares arquivados e dos finais ativos.
- `before_api.json` — Checkpoint e comparação da configuração antes da recriação.
- `api_recreated.json` — Identidade e instante de arranque da nova API.
- `final.json` — Health, previsões, identidades, Kubernetes e hora de estabilização.
- `SHA256SUMS_20261206.txt` — Manifesto dos cinco artefactos preliminares.
- `SHA256SUMS_20261214.txt` — Manifesto dos cinco artefactos finais.

As contagens SQL correspondem aos checkpoints documentados. Os identificadores de contentores, imagens e recursos Kubernetes foram pseudonimizados de forma consistente para permitir a comparação da baseline com o estado final. A validação definitiva da T20 e os cenários reais de resiliência continuam pendentes.
