"""Revisão US27/US30: a agregação no banco de GET /saude dá o mesmo resultado da versão anterior.

A versão anterior (uma linha por sondagem e por ciclo levada ao Python) fica copiada aqui como
referência. Massas aleatórias com semente fixa cobrem falhas, sondagens repetidas no mesmo minuto,
lacunas de monitoramento, ciclos nas bordas do período, ``prevista_em`` nula ou repetida e erros.
"""
import random
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from app import create_app, db
from app.models import ExecucaoColeta, LacunaColeta, VerificacaoSaude
from app.monitoramento import disponibilidade_mensal as modulo
from app.monitoramento.disponibilidade_mensal import _servico, disponibilidade_mensal
from app.monitoramento.sucesso_coleta import _FOLGA, _pct, classificar_ciclo, taxa_coleta

UTC = timezone.utc


@pytest.fixture
def app(tmp_path):
    aplicacao = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://", "MYSQL_SSL_CA": None})
    aplicacao.instance_path = str(tmp_path)
    with aplicacao.app_context():
        db.create_all()
        yield aplicacao
        db.session.remove()
        db.engine.dispose()


def taxa_coleta_anterior(inicio, corte, intervalo_seg):
    E = ExecucaoColeta
    linhas = (E.query.with_entities(E.id, E.estado, E.erro, E.prevista_em, E.iniciada_em, E.lacuna_id, E.recebidos)
              .filter(E.fonte == "OLHO_VIVO", E.iniciada_em >= inicio - _FOLGA, E.iniciada_em < corte + _FOLGA).all())
    ciclos = [c for c in linhas if inicio <= (c.prevista_em or c.iniciada_em) < corte]
    contagem, regras = Counter(), Counter()
    for ciclo in ciclos:
        categoria, regra = classificar_ciclo(ciclo)
        contagem[categoria] += 1
        regras[regra] += 1
    esperados = int((corte - inicio).total_seconds() // intervalo_seg) if corte > inicio else 0
    registrados = len(ciclos)
    nao_registrados = max(0, esperados - registrados)
    denominador = esperados - contagem["falha_fonte"]
    indeterminados = contagem["indeterminada"] + nao_registrados
    motivo = None
    if esperados == 0:
        motivo = "periodo_sem_ciclos_esperados"
    elif denominador <= 0:
        motivo = "todos_os_ciclos_esperados_tiveram_falha_da_fonte"
    previstas = Counter(c.prevista_em for c in ciclos if c.prevista_em is not None)
    return {
        "intervalo_configurado_seg": intervalo_seg, "ciclos_esperados": esperados, "ciclos_registrados": registrados,
        "ciclos_nao_registrados": nao_registrados, "ciclos_registrados_alem_do_esperado": max(0, registrados - esperados),
        "ciclos_com_prevista_em_repetida": sum(n - 1 for n in previstas.values() if n > 1),
        "sucessos": contagem["sucesso"], "falhas_proprias": contagem["falha_propria"],
        "falhas_fonte_excluidas": contagem["falha_fonte"], "indeterminados_registrados": contagem["indeterminada"],
        "indeterminados_total": indeterminados,
        "sucessos_sem_veiculos": sum(1 for c in ciclos if c.estado == "OK" and c.recebidos == 0),
        "regras_aplicadas": dict(sorted(regras.items())),
        "lacunas_vinculadas": sorted({c.lacuna_id for c in ciclos if c.lacuna_id}),
        "numerador": contagem["sucesso"], "denominador": max(denominador, 0),
        "percentual": _pct(contagem["sucesso"], denominador) if denominador > 0 else None,
        "percentual_maximo": (_pct(contagem["sucesso"], denominador - indeterminados)
                              if denominador - indeterminados > 0 else None),
        "motivo_sem_percentual": motivo,
        "formula": "sucessos / (esperados - falhas_fonte); indeterminados e não registrados "
                   "permanecem no denominador; percentual_maximo os exclui",
    }


def servicos_anteriores(inicio, corte, parcial):
    V = VerificacaoSaude
    minutos, registros = {c: {} for c in ("API", "PAINEL")}, {"API": 0, "PAINEL": 0}
    for componente, instante, estado in (V.query.with_entities(V.componente, V.verificada_em, V.estado)
                                         .filter(V.verificada_em >= inicio, V.verificada_em < corte)):
        minuto = instante.astimezone(UTC).replace(second=0, microsecond=0)
        minutos[componente][minuto] = minutos[componente].get(minuto, True) and estado == "OK"
        registros[componente] += 1
    servicos = {}
    for componente, grupo in minutos.items():
        servicos[componente] = _servico(grupo, inicio, corte, parcial)
        servicos[componente]["sondagens_registradas"] = registros[componente]
        servicos[componente]["sondagens_adicionais_no_mesmo_minuto"] = registros[componente] - len(grupo)
    return servicos


ERROS = [None, "SPTRANS_HTTP_503", "SPTransRespostaInvalidaError", "SPTransTimeoutError", "SPTRANS_HTTP_429",
         "SPTRANS_HTTP_401", "OperationalError", "PROCESSO_INTERROMPIDO", "ValueError"]


def massa(semente, inicio, fim):
    aleatorio = random.Random(semente)
    total = int((fim - inicio).total_seconds() // 60)
    lacunas = [LacunaColeta(id=f"lac-{semente}-{k}", inicio=inicio + timedelta(minutes=aleatorio.randrange(total)),
                            fim=None, causa="SPTRANS_HTTP_503", fonte="OLHO_VIVO") for k in range(3)]
    db.session.add_all(lacunas)
    for minuto in range(-30, total + 30):  # inclui sondagens e ciclos fora do período (bordas)
        t = inicio + timedelta(minutes=minuto)
        for componente in ("API", "PAINEL"):
            if aleatorio.random() < 0.15:
                continue  # minuto sem sondagem
            for _ in range(1 + (aleatorio.random() < 0.1)):  # às vezes duas sondagens no minuto
                estado = aleatorio.choice(["OK"] * 12 + ["INDISPONIVEL", "DEGRADADO"])
                db.session.add(VerificacaoSaude(componente=componente, verificada_em=t + timedelta(
                    seconds=aleatorio.randrange(60), microseconds=aleatorio.randrange(10**6)), estado=estado,
                    latencia_ms=10, detalhe="OK" if estado == "OK" else "HTTP_ERRO", alvo="teste"))
        for meio in (0, 30):
            if aleatorio.random() < 0.05:
                continue  # ciclo não registrado
            prevista = t + timedelta(seconds=meio)
            estado = aleatorio.choice(["OK"] * 10 + ["FALHA", "FALHA", "PARCIAL", "EM_ANDAMENTO"])
            db.session.add(ExecucaoColeta(
                fonte=aleatorio.choice(["OLHO_VIVO"] * 20 + ["OUTRA"]),
                prevista_em=None if aleatorio.random() < 0.05 else (prevista if aleatorio.random() < 0.97
                                                                     else prevista - timedelta(seconds=30)),
                iniciada_em=prevista + timedelta(seconds=aleatorio.choice([0, 1, 2, 240])),
                estado=estado, erro=aleatorio.choice(ERROS) if estado != "OK" else aleatorio.choice([None, "SPTransTimeoutError"]),
                recebidos=aleatorio.choice([0, 10, 500]),
                lacuna_id=aleatorio.choice(lacunas).id if estado == "FALHA" and aleatorio.random() < 0.5 else None))
    db.session.commit()


@pytest.mark.parametrize("semente", [1, 2, 3])
def test_agregacao_no_banco_igual_a_versao_anterior(app, semente):
    inicio = datetime(2026, 2, 1, 3, tzinfo=UTC)  # fevereiro/2026 em São Paulo, recortado a 6 h
    corte = inicio + timedelta(hours=6)
    massa(semente, inicio, corte)
    for fim in (corte, inicio + timedelta(minutes=97), inicio):  # período inteiro, parcial e vazio
        assert taxa_coleta(inicio, fim, 30) == taxa_coleta_anterior(inicio, fim, 30)
        for parcial in (True, False):
            novo = {c: modulo._servico_no_banco(c, inicio, fim, parcial) for c in ("API", "PAINEL")}
            assert novo == servicos_anteriores(inicio, fim, parcial)


def test_relatorio_mensal_completo_igual(app):
    inicio = datetime(2026, 2, 1, 3, tzinfo=UTC)
    massa(9, inicio, inicio + timedelta(hours=3))
    agora = inicio + timedelta(hours=2, minutes=13, seconds=40)  # mês em andamento
    novo = disponibilidade_mensal("2026-02", agora=agora, intervalo_coleta_seg=30)
    corte = agora.replace(second=0, microsecond=0)
    assert novo["servicos"]["API"] == servicos_anteriores(inicio, corte, True)["API"]
    assert novo["servicos"]["PAINEL"] == servicos_anteriores(inicio, corte, True)["PAINEL"]
    referencia = taxa_coleta_anterior(inicio, corte, 30)
    assert {k: v for k, v in novo["servicos"]["COLETA"].items() if k in referencia} == referencia
