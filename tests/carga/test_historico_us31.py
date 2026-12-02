"""US31-T03: fonte simulada do ensaio combinado com o ciclo resiliente de produção (US29).

Relógio controlado e SQLite: comprovam o comportamento (formato, deduplicação, retentativas,
lacuna e retomada), não desempenho — os tempos reais vêm do ensaio em MySQL (docs/desempenho).
"""
import time

import pytest

from app import db
from app.models import ExecucaoColeta, LacunaColeta, RegistroBrutoGPS
from tests.carga.coletor_com_falhas import FonteSimulada
from tests.resiliencia.test_us29 import Clock, contexto, montar  # noqa: F401 (fixture)


class Fonte(FonteSimulada):
    veiculos, linhas = 200, 40


@pytest.fixture
def fonte():
    Fonte.reiniciar()
    return Fonte


def no_minuto(fonte, minuto):
    fonte.inicio = time.monotonic() - minuto * 60 - 1


def test_formato_de_posicao_e_70_porcento_de_novas(fonte):
    from app.coleta.bus_collector import BusCollector

    primeira = fonte().buscar_todas_posicoes()
    assert len(primeira["l"]) == 40 and sum(l["qv"] for l in primeira["l"]) == 200
    registros = BusCollector._ler_frota(primeira, 1, None)
    assert len(registros) == 200 and all(r.horario_gps and r.latitude and r.linha_origem for r in registros)
    anteriores = {v["p"]: v["ta"] for l in primeira["l"] for v in l["vs"]}
    segunda = fonte().buscar_todas_posicoes()
    mudaram = sum(v["ta"] != anteriores[v["p"]] for l in segunda["l"] for v in l["vs"])
    assert 0.6 < mudaram / 200 < 0.8
    assert all(v["ta"] >= anteriores[v["p"]] for l in segunda["l"] for v in l["vs"])


def test_plano_de_falhas_recupera_na_terceira_e_na_sexta_e_derruba_no_minuto_7(fonte):
    from app.integrations.sptrans import SPTransHTTPError

    def tentativas_ate_sucesso():
        for n in range(1, 7):
            try:
                fonte().buscar_todas_posicoes()
                return n
            except SPTransHTTPError:
                continue
        return None

    no_minuto(fonte, 5)
    assert tentativas_ate_sucesso() == 3
    assert tentativas_ate_sucesso() == 1          # só o primeiro ciclo do minuto falha
    no_minuto(fonte, 10)
    assert tentativas_ate_sucesso() == 6          # 5 novas tentativas: o limite da US29
    no_minuto(fonte, 7)
    assert tentativas_ate_sucesso() is None       # queda: esgota as tentativas


def test_ciclo_de_producao_deduplica_retenta_registra_lacuna_e_retoma(contexto, tmp_path, fonte):
    clock = Clock()
    servico, *_ = montar(tmp_path, clock, None)
    servico.cliente = fonte
    total1 = servico.coletar_ciclo(clock.agora())
    clock.t += 30
    total2 = servico.coletar_ciclo(clock.agora())
    assert total1 == 200 and 100 < total2 < 180          # posições repetidas não são gravadas de novo
    assert RegistroBrutoGPS.query.count() == total1 + total2
    no_minuto(fonte, 10)
    clock.t += 30
    assert servico.coletar_ciclo(clock.agora()) > 0
    assert clock.esperas[-5:] == [1, 2, 4, 8, 16]         # espera crescente, 5 novas tentativas
    no_minuto(fonte, 7)
    clock.t += 30
    assert servico.coletar_ciclo(clock.agora()) == 0
    falha = ExecucaoColeta.query.order_by(ExecucaoColeta.id.desc()).first()
    assert falha.estado == "FALHA" and falha.tentativas == 6 and falha.erro == "SPTRANS_HTTP_503"
    brutos = RegistroBrutoGPS.query.count()
    assert LacunaColeta.query.filter(LacunaColeta.id == falha.lacuna_id).count() == 1
    no_minuto(fonte, 8)                                    # fonte volta: retomada automática
    clock.t += 30
    assert servico.coletar_ciclo(clock.agora()) > 0
    assert ExecucaoColeta.query.order_by(ExecucaoColeta.id.desc()).first().estado == "OK"
    assert RegistroBrutoGPS.query.filter(RegistroBrutoGPS.execucao_id == falha.id).count() == 0
    assert RegistroBrutoGPS.query.count() > brutos
    assert db.session.execute(db.text("SELECT COUNT(*) FROM (SELECT prefixo_origem, horario_gps FROM registros_gps "
                                      "GROUP BY 1, 2 HAVING COUNT(*) > 1) d")).scalar() == 0
