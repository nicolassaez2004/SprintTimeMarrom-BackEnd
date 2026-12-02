# US09 → S3 — arquivamento dos brutos diários

Código: [app/integrations/s3.py](../app/integrations/s3.py) (cliente),
[app/exportacoes/arquivamento.py](../app/exportacoes/arquivamento.py) (serviço e CLI) e
[app/core/lote.py](../app/core/lote.py) (aplicação dos processos em lote).
Testes: `tests/exportacoes/test_arquivamento_s3.py`.

Atende ao critério da US32 ("backup diário dos brutos em local separado") com o
arquivo da US09, sem alterar a exportação, a publicação, o catálogo ou as rotas
de download existentes. **Desabilitado por padrão.**

## O que é reaproveitado

| Etapa | Função existente |
|---|---|
| Parquet do dia D (São Paulo), em lotes de 5.000 | `parquet.gerar_parquet_diario`, via `parquet._exportar` |
| Recibo `.publicacao.json` (horário real + SHA-256) | `parquet._exportar` (US09-T03) |
| Dado atrasado | `parquet._gravado_apos` |
| Conferência de todos os registros e campos | `conferencia.conferir_parquet` (streaming no banco e no arquivo) |
| Lacunas do dia (início, fim, causa) | `qualidade.service.consolidar_qualidade` (US13) |

## Chaves no bucket (formato `time-marrom-brutos-s3-v2`)

```
{S3_PREFIXO}/brutos/registros_gps/ano=AAAA/mes=MM/dia=AAAA-MM-DD/sha256=<sha do Parquet>/
    registros_gps_AAAA-MM-DD.parquet
    registros_gps_AAAA-MM-DD.publicacao.<sha16>.json
    conferencia-AAAA-MM-DD.<sha16>.json
    qualidade-coleta-AAAA-MM-DD.<sha16>.json
    manifesto-<revisao16>.json          (gravado por último)
```

- **Revisão** = SHA-256 de (Parquet, recibo, relatório de lacunas sem o carimbo
  `gerado_em`). Todos os objetos e o manifesto são endereçados pelo conteúdo:
  - novo Parquet (dado atrasado) → outra pasta `sha256=`;
  - mesmo Parquet com recibo ou lacunas diferentes (ex.: lacuna encerrada
    depois do arquivamento) → outro `manifesto-<revisao>.json` na mesma pasta,
    com `revisao_anterior` e `motivo_revisao = METADADOS_ALTERADOS`;
  - a mesma revisão nunca é reenviada (idempotência); só o carimbo de horário
    diferente não gera revisão.
- **Revisão vigente** de um dia: o manifesto com maior `arquivado_em` em
  `dia=AAAA-MM-DD/`. Revisões anteriores permanecem; nada é sobrescrito nem
  removido (no bucket e no MySQL).
- **Conferência reaproveitada** quando o Parquet e o recibo são os mesmos de uma
  revisão anterior (os brutos são imutáveis, US12): o manifesto aponta a
  conferência anterior (`reutilizada_de`). Recibo diferente → nova conferência,
  porque o prazo depende do horário de publicação.
- **Sem sobrescrita:** todo `PutObject` usa `If-None-Match: *`. Conteúdo igual
  já publicado é aceito; conteúdo diferente na mesma chave é erro. Dois
  processos publicando a mesma revisão ao mesmo tempo não é erro.
- **Integridade:** o SHA-256 vai em `x-amz-checksum-sha256` (o S3 recusa bytes
  divergentes) e é reconferido com `HeadObject` + `ChecksumMode=ENABLED`.
  `--verificacao-completa` também relê o Parquet do bucket em blocos de 8 MiB.
- **Manifesto por último:** só depois de todos os objetos conferidos. Revisão
  sem manifesto = incompleta; a próxima execução retoma e reaproveita os
  objetos já enviados.
- **Retries:** `botocore` em modo `standard` (`S3_TENTATIVAS`, padrão 5).

## Prazo versus integridade

`conferencia.situacao` no manifesto:

| Situação | Condição | Arquiva? |
|---|---|---|
| `APROVADO` | conteúdo, metadados, SHA-256 e recibo conferem; publicado até 06:00 de D+1 | sim |
| `INTEGRO_FORA_DO_PRAZO` | tudo confere, mas publicado depois do prazo | sim, com `prazo_atendido: false` |
| — | conteúdo, metadados, SHA-256 do arquivo, contagem, hash das linhas ou recibo ligado ao hash divergem | **não**: nenhum manifesto, nenhuma conferência enviada |

O prazo nunca é ajustado: um dia histórico publicado agora fica registrado como
fora do prazo.

## Varredura dos dias pendentes

`arquivar_pendentes` considera **todos os dias encerrados desde o primeiro ciclo
de coleta**, não só os 7 dias de revisão da US09-T02. Depois de uma interrupção
maior que 7 dias, todos os dias faltantes são exportados (pelo fluxo da US09,
com recibo e prazo verdadeiros) e arquivados. Dias sem coleta geram Parquet com
0 registros e o relatório de lacunas do dia: a falta de coleta fica registrada.

Sem chamar o S3, um dia é considerado em dia quando o registro local
`arquivamento-AAAA-MM-DD.json` confere com o recibo atual, com a geração do
Parquet, sem dado atrasado, e com a **assinatura de cobertura** (lacunas,
ciclos do dia e vizinhos, versões GTFS — consultas indexadas). Diferença na
assinatura só provoca o recálculo do relatório; nova revisão só se ele mudar.

No agendador (`app.tarefas`): a janela de 7 dias é revista a cada volta e todos
os dias, no máximo a cada hora (e na primeira volta após um reinício). Um dia
arquivado por volta; um dia com falha não impede os demais e a falha é
reportada ao agendador, que tenta de novo depois.

## Processos em lote (timeouts)

A API mantém os limites da US27-T03 (15 s de `read_timeout` e
`max_execution_time` por sessão). `app.core.lote.criar_app_lote` remove só o
limite por consulta da sessão do processo em lote (`SET SESSION
max_execution_time=0`, `read_timeout` 600 s), apenas para MySQL; nenhuma
configuração global do servidor muda. Usado por `python -m app.tarefas`,
`python -m scripts.conferir_parquet` e `python -m app.exportacoes.arquivamento`.
Sem isso, a conferência de um dia real é interrompida pelo MySQL (erro 3024).

## Configuração (`.env` / variáveis de ambiente)

| Variável | Padrão | Uso |
|---|---|---|
| `S3_ARQUIVAMENTO_HABILITADO` | `false` | Liga o arquivamento |
| `S3_BUCKET` | — | Bucket de destino (obrigatório se habilitado) |
| `S3_REGIAO` | padrão do boto3 | Região do bucket, ex.: `us-east-2` |
| `S3_PREFIXO` | `producao` | Separa ambientes (ex.: `testes/2026-12-01`) |
| `S3_ENDPOINT_URL` | AWS | Só para compatíveis com S3 em testes locais |
| `S3_TENTATIVAS` | `5` | Tentativas por requisição; inteiro maior ou igual a 1 |

Credenciais: somente a cadeia padrão do boto3 (no EC2, a IAM Role da instância).
Nenhuma chave de acesso é lida da configuração do projeto. Permissões usadas:
`s3:PutObject`, `s3:GetObject` (inclui HeadObject) e `s3:ListBucket`.
`s3:DeleteObject` não é necessária.

## Executar

```bash
python -m app.exportacoes.arquivamento --data 2026-11-24 --verificacao-completa
python -m app.exportacoes.arquivamento --pendentes   # todos os dias encerrados pendentes
```

Com `S3_ARQUIVAMENTO_HABILITADO=true`, o processo `python -m app.tarefas` executa
`arquivar_brutos_s3` logo após `publicar_brutos`.

## Limites conhecidos

- **CPU.** Validação no EC2 (t2.small) com 24/11/2026 (555.081 registros):
  exportação ~26 s e conferência + envio + releitura ~130 s a ~96% de 1 vCPU;
  RSS máximo 264 MB. Um dia completo de coleta (~19 milhões de registros) deve
  levar da ordem de 1 h de CPU, que consome créditos da instância burstable;
  enquanto isso, as demais tarefas periódicas do mesmo processo esperam.
- **Manifestos v1** (`manifesto.json`, da primeira validação) não são lidos
  como revisão anterior; ficam apenas no prefixo de testes.

## Fora deste escopo

Retenção/exclusão de brutos no MySQL, leitura de períodos antigos a partir do S3
(US28, US12-T04, `/downloads/brutos`) e integração com o `FileStore`.
