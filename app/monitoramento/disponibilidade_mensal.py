"""US30-T02: disponibilidade mensal por serviço, com lacunas de monitoramento explícitas.

Período: mês civil de ``America/Sao_Paulo`` → ``[início, fim)`` em UTC; em mês
corrente, o corte é o último minuto completo (``mes_parcial = true``).

API e PAINEL (sondagens ``VerificacaoSaude``), por minuto UTC:

- minuto com sondagem: sucesso só se todas as sondagens dele foram OK;
- minuto sem sondagem: **lacuna de monitoramento** — não é sucesso nem queda.

    percentual_observado = sucessos / minutos_observados
    limite_inferior      = sucessos / minutos_esperados            (lacunas = queda)
    limite_superior      = (sucessos + lacunas) / minutos_esperados (lacunas = sucesso)

Meta de 99% (``>=``; exatamente 99% atende): ``meta_atendida`` é ``true`` só em
mês encerrado com limite inferior ≥ 99, ``false`` só com limite superior < 99;
nos demais casos é ``null`` com motivo (mês parcial ou lacunas que impedem
concluir). Falha da fonte (SPTrans) não existe nestas séries: uma resposta HTTP
ruim da API é indisponibilidade observada, qualquer que seja a causa.

Coleta: ``sucesso_coleta.taxa_coleta``, a única série que exclui falhas da fonte.

Desempenho (revisão US27/US30): as contagens por minuto são feitas no banco. Só voltam ao Python
os minutos com falha e os blocos contíguos de minutos sondados (lacunas = complemento), em vez de
uma linha por sondagem (≈ 88 mil por mês). O resultado é o mesmo de ``_servico``.
"""
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from flask import current_app
from sqlalchemy import Integer, bindparam, cast, func, literal_column, select

from app import db
from app.core.tempo import FUSO
from app.models import UTCDateTime, VerificacaoSaude
from app.monitoramento.sucesso_coleta import taxa_coleta

META = Decimal(99)
MINUTO = timedelta(minutes=1)
LIMITE_LISTAS = 50


def limites_mes(valor):
    if not isinstance(valor, str) or not re.fullmatch(r"\d{4}-\d{2}", valor):
        raise ValueError("mês deve estar no formato AAAA-MM")
    ano, mes = map(int, valor.split("-"))
    if not 1 <= mes <= 12 or ano < 1:
        raise ValueError("mês inválido")
    inicio = datetime(ano, mes, 1, tzinfo=FUSO)
    seguinte = datetime(ano + (mes == 12), mes % 12 + 1, 1, tzinfo=FUSO)
    return inicio.astimezone(timezone.utc), seguinte.astimezone(timezone.utc)


def _pct(n, d):
    return float((Decimal(n) * 100 / d).quantize(Decimal("0.0001"))) if d else None


def _intervalos(minutos):
    """Minutos ordenados → [(início, fim_exclusivo, quantidade)] contíguos."""
    blocos = []
    for minuto in minutos:
        if blocos and blocos[-1][1] == minuto:
            blocos[-1] = (blocos[-1][0], minuto + MINUTO, blocos[-1][2] + 1)
        else:
            blocos.append((minuto, minuto + MINUTO, 1))
    return blocos


def _lista(blocos, **extra):
    itens = [{"inicio": a.isoformat(), "fim_exclusivo": b.isoformat(), "minutos": n, **extra}
             for a, b, n in reversed(blocos)][:LIMITE_LISTAS]
    return {"total": len(blocos), "truncado": len(blocos) > LIMITE_LISTAS, "itens": itens}


def _servico(minutos, inicio, corte, parcial):
    """A partir de {minuto: todas_ok}; referência da versão agregada no banco."""
    esperados = int((corte - inicio) / MINUTO) if corte > inicio else 0
    todos = [inicio + i * MINUTO for i in range(esperados)]
    falhas = _intervalos([m for m in sorted(minutos) if not minutos[m]])
    sem_medicao = _intervalos([m for m in todos if m not in minutos])
    return _montar(esperados, len(minutos), sum(1 for ok in minutos.values() if ok), falhas, sem_medicao, parcial)


def _minuto_desde(coluna, inicio):
    """Minutos inteiros desde ``inicio`` (alinhado ao minuto), calculados no banco."""
    referencia = bindparam("inicio_minuto", inicio, type_=UTCDateTime(), unique=True)
    if db.session.get_bind().dialect.name == "sqlite":
        segundos = cast(func.strftime("%s", coluna), Integer) - cast(func.strftime("%s", referencia), Integer)
        return segundos.self_group().op("/")(60)  # divisão inteira do SQLite
    return func.timestampdiff(literal_column("MINUTE"), referencia, coluna)


def _servico_no_banco(componente, inicio, corte, parcial):
    """Mesmo resultado de ``_servico``, com três consultas agregadas pelo índice (componente, instante)."""
    V = VerificacaoSaude
    minuto = _minuto_desde(V.verificada_em, inicio).label("m")
    filtro = (V.componente == componente, V.verificada_em >= inicio, V.verificada_em < corte)
    registros, observados = db.session.execute(
        select(func.count(), func.count(func.distinct(minuto))).where(*filtro)).one()
    falhas = [inicio + m * MINUTO for m in db.session.execute(
        select(minuto).where(*filtro, V.estado != "OK").distinct().order_by(minuto)).scalars()]
    # Blocos contíguos de minutos sondados ("ilhas"): minuto − posição é constante dentro do bloco.
    distintos = select(minuto).where(*filtro).distinct().subquery()
    # ROW_NUMBER é BIGINT UNSIGNED no MySQL: sem o CAST, minuto 0 − 1 estoura em vez de dar −1.
    posicao = cast(func.row_number().over(order_by=distintos.c.m), Integer)
    grupos = select(distintos.c.m, (distintos.c.m - posicao).label("g")).subquery()
    ilhas = db.session.execute(select(func.min(grupos.c.m), func.max(grupos.c.m))
                               .group_by(grupos.c.g).order_by(func.min(grupos.c.m))).all()
    esperados = int((corte - inicio) / MINUTO) if corte > inicio else 0
    sem_medicao, cursor = [], 0
    for a, b in ilhas:
        if a > cursor:
            sem_medicao.append((inicio + cursor * MINUTO, inicio + a * MINUTO, a - cursor))
        cursor = b + 1
    if cursor < esperados:
        sem_medicao.append((inicio + cursor * MINUTO, inicio + esperados * MINUTO, esperados - cursor))
    servico = _montar(esperados, observados, observados - len(falhas), _intervalos(falhas), sem_medicao, parcial)
    servico["sondagens_registradas"] = registros
    servico["sondagens_adicionais_no_mesmo_minuto"] = registros - observados
    return servico


def _montar(esperados, observados, sucessos, falhas, sem_medicao, parcial):
    lacunas = esperados - observados
    inferior, superior = _pct(sucessos, esperados), _pct(sucessos + lacunas, esperados)
    if esperados == 0:
        meta, motivo = None, "periodo_sem_minutos_esperados"
    elif parcial:
        meta, motivo = None, "mes_parcial"
    elif Decimal(sucessos) * 100 >= META * esperados:
        meta, motivo = True, None
    elif Decimal(sucessos + lacunas) * 100 < META * esperados:
        meta, motivo = False, None
    else:
        meta, motivo = None, "lacunas_de_monitoramento_impedem_concluir"
    return {
        "minutos_esperados": esperados, "minutos_observados": observados,
        "minutos_sucesso": sucessos, "minutos_falha": observados - sucessos,
        "minutos_sem_medicao": lacunas,
        "numerador": sucessos, "denominador_observado": observados,
        "percentual_observado": _pct(sucessos, observados),
        "percentual_cobertura": _pct(observados, esperados),
        "limite_inferior": inferior, "limite_superior": superior,
        "meta_percentual": float(META), "meta_atendida": meta, "motivo_meta_indefinida": motivo,
        "incidentes": _lista(falhas, tipo="INDISPONIBILIDADE_OBSERVADA"),
        "lacunas_monitoramento": _lista(sem_medicao, tipo="SEM_MEDICAO"),
    }


def disponibilidade_mensal(mes, *, agora=None, intervalo_coleta_seg=None):
    inicio, fim = limites_mes(mes)
    agora = agora or datetime.now(timezone.utc)
    if agora.tzinfo is None or agora.utcoffset() is None:
        raise ValueError("agora deve ter fuso horário")
    agora = agora.astimezone(timezone.utc)
    if agora < inicio:
        raise ValueError("mês futuro")
    corte = min(fim, agora.replace(second=0, microsecond=0))  # só minutos completos
    parcial = corte < fim
    servicos = {componente: _servico_no_banco(componente, inicio, corte, parcial) for componente in ("API", "PAINEL")}
    intervalo = intervalo_coleta_seg or current_app.config["GPS_COLLECTION_INTERVAL_SECONDS"]
    coleta = taxa_coleta(inicio, corte, intervalo)
    coleta["meta_percentual"] = float(META)
    if coleta["percentual"] is None:
        coleta["meta_atendida"], coleta["motivo_meta_indefinida"] = None, coleta["motivo_sem_percentual"]
    elif parcial:
        coleta["meta_atendida"], coleta["motivo_meta_indefinida"] = None, "mes_parcial"
    elif Decimal(coleta["numerador"]) * 100 >= META * coleta["denominador"]:
        coleta["meta_atendida"], coleta["motivo_meta_indefinida"] = True, None
    elif (coleta["denominador"] - coleta["indeterminados_total"] > 0 and Decimal(coleta["numerador"]) * 100
          < META * (coleta["denominador"] - coleta["indeterminados_total"])):
        coleta["meta_atendida"], coleta["motivo_meta_indefinida"] = False, None
    else:
        coleta["meta_atendida"], coleta["motivo_meta_indefinida"] = None, "ciclos_indeterminados_impedem_concluir"
    return {
        "mes": mes, "fuso_mes": "America/Sao_Paulo", "inicio_utc": inicio.isoformat(),
        "fim_mes_utc": fim.isoformat(), "corte_exclusivo_utc": corte.isoformat(),
        "mes_parcial": parcial,
        "servicos": {"API": servicos["API"], "PAINEL": servicos["PAINEL"], "COLETA": coleta},
        "politica_lacunas": "Minuto sem sondagem não é sucesso nem queda; a meta só é concluída "
                            "quando os limites inferior e superior concordam.",
    }
