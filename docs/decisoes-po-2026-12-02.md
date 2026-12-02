# Decisões do PO — 2026-12-02 (véspera da apresentação)

Levantamento das decisões que estavam pendentes no código e nos docs, com a escolha
feita. Critério: destravar o que hoje aparece vazio, 409 ou `PENDENTE`, sem mudar
contrato de API nem esquema de banco às vésperas da apresentação. Onde a regra
provisória já funcionava, ela foi **confirmada**.

Os valores numéricos são padrões de `app/config.py` e podem ser sobrescritos pelo
`.env` (ver `.env.example`). Os módulos continuam tratando `None` como indefinido.

## Implementadas nesta branch

| # | História | Decisão | Onde |
|---|---|---|---|
| 1 | US19-T03 | Métrica mensal do ranking de atraso: **MEDIA** | `PROPAGACAO_RANKING_METRICA` |
| 2 | US08-T01 | Velocidade plausível: **1 a 80 km/h** (fora disso a amostra é descartada) | `VELOCIDADE_MINIMA_KMH`, `VELOCIDADE_MAXIMA_KMH` |
| 3 | US08-T02 | Média por janela: **ESPACIAL** (Σ distância ÷ Σ tempo), padrão de engenharia de tráfego | `VELOCIDADE_MEDIA_METODO` |
| 4 | US19-T02 | Intervalo máximo chegada → próxima partida do mesmo veículo: **1800 s** | `PROPAGACAO_INTERVALO_MAXIMO_SEG` |
| 5 | US24 | Frequência por distrito/subprefeitura (base parada): **Σ passagens ÷ Σ horas das paradas distintas** = passagens/h por parada. Outras unidades não percentuais (CV, min, s) seguem `AGREGACAO_NAO_SUPORTADA` | `app/consultas/mapas.py` |

## Confirmadas (regra atual vira regra oficial)

| História | Regra |
|---|---|
| US08-T01 | Lacuna máxima herda os 120 s da US15-T01; geometria inválida sem fallback; linha/sentido com mais de um trajeto sem amostras |
| US08-T02 | Atribuição pelo instante de origem; sem cobertura mínima (proporção publicada); coleta incompleta não anula o valor, só sinaliza |
| US14 | Tolerância = metade do intervalo até a partida vizinha, limitada a 15 min; janela "dia" = dia civil de São Paulo |
| US16 | Denominador = viagens fixas pareadas e confirmadas; viagem com cobertura < 80% conta (sinalizada); sem amostra mínima |
| US17/US18 | Mínimo de 2 intervalos (aceita uma passagem da janela anterior); desvio padrão populacional; excesso entre faixas = ΣH² ÷ 2ΣH |
| US19-T02 | Pearson com no mínimo 3 pares; pares com troca de linha descartados |
| US19-T03 | Mínimo de 1 variação válida por trecho; trechos com redução aparecem quando há menos de 20 com aumento; versões misturadas deixam o trecho sem valor |
| US06 | Raio máximo trecho → estação: 25 km |
| US26 | Coleta 100% falha: valor publicado com aviso (não suprimido) |
| US20-T02C | 3 tentativas, sem espera, nos recálculos |
| US20 | Duração máxima técnica de 24 h para viagem não reconstruída |
| US28 | Período máximo 31 dias, 3 tentativas, reserva de 15 min; a meta de 15 min não vale após falha do worker |
| US29 | Slot perdido durante retentativas conta como "sem registro" |
| US30-T03B | Medição "antiga" após 5 min |
| US10 | CSV com `,` e `.`, horários em UTC (mudar quebraria consumidores atuais) |
| US02/US01 | Importação da rede GTFS continua manual (`python -m app.gtfs`); coleta de garagem fora |

## Decididas, implementação depois da apresentação

| História | Decisão | Por que não agora |
|---|---|---|
| US19-T01 | Horários previstos por parada: partidas `OFICIAL` herdam os tempos da viagem GTFS de mesma saída; usar `arrival_time` nas intermediárias. Tabela `horarios_previstos_parada` | Exige migração revisada e mudança na geração de partidas. Até lá o ranking (US19) fica vazio em produção |
| US20 | Dado tardio aceito até 06:00 de D+1 (mesmo prazo da publicação diária, US09-T03); depois disso só por recálculo versionado | Destrava a US20-T01A, mas exige implementar o fechamento |
| US20/US25 | Recálculo gera nova versão exportável; versões provisórias exportáveis por 30 dias, consolidadas sem prazo; `exportacoes/` fora do backup (regenerável) | Expiração ainda não implementada |
| US20-T02C | Esgotamento de tentativas gera alerta pela caixa/webhook da coleta | Ligação com `ALERTA_WEBHOOK_URL` a fazer |
| US30 | "DEGRADADO" acima de 2 s de latência | Classificação a implementar no monitor |
| US31 | Brutos ficam 90 dias no MySQL; depois só no S3/Parquet (US09). A US31 mede com essa retenção | Rotina de expurgo a implementar; reabre a validação da US31 |
