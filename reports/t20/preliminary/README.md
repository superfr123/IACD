# T20 — Validação preliminar

A validação foi realizada em 14/12/2026 na VM Linux `ubuntu22`, projeto Compose `iacd`, commit `620c5c7a8de9c5b67c23dae4aee4fc5e3722403b`, Python `3.14.11` e `validation.py` `t20.2`. O worker ainda utilizava os modelos de 06/12 (`eta-t12.1-20261206T230123Z+risk-t13.1-20261206T230110Z`). O objetivo foi medir latência, frescura, cobertura live e quota observada antes da integração final.

O resultado preliminar equivale a p95 de **9,45 s** em **38 939 relatos**. Os quatro serviços foram preservados e não existiam recursos `iacd-test` antes ou depois. O preflight confirmou por booleanos que `INTERNAL_API_KEY` estava definida e coincidia na API e no worker.

## Testes unitários e resiliência

A saída do terminal da sessão original registou 23 testes aprovados em `test_resilience.py` e 21 em `test_validation.py`, **44/44** no total. Os JSON originais do preflight e da validação não contêm o transcript desses testes. Esta nota identifica a origem do resultado. Os testes unitários não substituem os cenários reais de resiliência.

O ensaio 9/9 do `resilience` após T20.2 continua pendente. A execução preliminar não iniciou o projeto descartável, pois dois collectors com a mesma chave e polling independente não garantiam o intervalo mínimo BODS.

## Evidências

- `preflight.json` — Baseline, booleanos das chaves, isolamento, commit e Python.
- `postflight.json` — Comparação operacional e ausência de iacd-test.
- `validation_20261214T030339Z.json` — Métricas agregadas e amostragem live.
- `validation_20261214T030339Z.md` — Relatório de publicação derivado do JSON da mesma execução.
- `validation_20261214T030339Z_logs.txt` — Resumo sanitizado de logs por serviço e resultados BODS.

A cobertura live de 96,88% assenta em 12 amostras da API e não representa as 24 h completas. As métricas BODS abrangem payloads armazenados por um collector e os logs disponíveis. Uma ausência de erros nos logs não comprova a quota de todas as tentativas ou de dois collectors em simultâneo. A validação de 24 h com os modelos finais continua pendente.
