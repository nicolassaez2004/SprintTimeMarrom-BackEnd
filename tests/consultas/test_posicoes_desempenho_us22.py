"""US22 (desempenho): dica de índice da última posição por veículo, só no MySQL.

No MySQL 8.4 do EC2 o otimizador escolhia uq_registros_gps_prefixo_horario +
filesort na subconsulta por veículo (~18 s, acima do read_timeout de 15 s).
Estes testes fixam que a dica existe só no dialeto MySQL, aponta para o índice
(prefixo_origem, coletado_em) do modelo e não muda o resultado da consulta.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import mysql

from app import create_app, db
from app.consultas import posicoes
from app.consultas.posicoes import INDICE_ULTIMA_POSICAO, ultimas_posicoes
from app.models import ExecucaoColeta, RegistroBrutoGPS, Veiculo

AGORA = datetime(2026, 12, 1, 16, 38, 40, tzinfo=timezone.utc)
DICA = f"FORCE INDEX ({INDICE_ULTIMA_POSICAO})"


@pytest.fixture
def app():
    aplicacao = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://",
                            "MYSQL_SSL_CA": None})
    with aplicacao.app_context():
        event.listen(db.engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
        db.create_all()
        yield aplicacao
        db.session.remove()
        db.engine.dispose()


def _ciclo(segundos_atras):
    instante = AGORA - timedelta(seconds=segundos_atras)
    execucao = ExecucaoColeta(iniciada_em=instante, prevista_em=instante, estado="OK",
                              novos_persistidos=1)
    db.session.add(execucao)
    db.session.flush()
    return execucao, instante


def _bruto(execucao, coletado, prefixo, linha, *, horario_gps=True, lat=-23.55, lon=-46.63,
           atraso_gps=5):
    if db.session.get(Veiculo, prefixo) is None:
        db.session.add(Veiculo(prefixo=prefixo))
    registro = RegistroBrutoGPS(
        execucao_id=execucao.id, veiculo_prefixo=prefixo, prefixo_origem=prefixo,
        linha_origem=linha, sentido_origem="1", latitude=lat, longitude=lon,
        horario_gps=coletado - timedelta(seconds=atraso_gps) if horario_gps else None,
        coletado_em=coletado, payload={"p": prefixo},
    )
    db.session.add(registro)
    return registro


def _massa():
    """Veículos com várias posições na janela, troca de linha, registros inválidos,
    empate no mesmo ciclo e posições fora da janela de 24 h."""
    for segundos in (90_000, 7_200, 3_600, 600, 300, 120, 45, 20):
        execucao, coletado = _ciclo(segundos)
        for i in range(6):
            prefixo = f"{11000 + i}"
            linha = "718" if (i + segundos) % 2 else "8000"
            _bruto(execucao, coletado, prefixo, linha, lat=-23.5 - segundos / 1e6, lon=-46.6 - i / 1e3)
        # GPS sem horário não substitui a última posição válida.
        _bruto(execucao, coletado, "11000", "999", horario_gps=False)
    # Empate de coletado_em no mesmo ciclo (horários GPS distintos): vence o maior id.
    execucao, coletado = _ciclo(10)
    _bruto(execucao, coletado, "12000", "718", lat=-23.1, atraso_gps=5)
    _bruto(execucao, coletado, "12000", "718", lat=-23.2, atraso_gps=8)
    # Só posição antiga (dentro da janela, fora dos 60 s) e só posição fora da janela.
    execucao, coletado = _ciclo(5_000)
    _bruto(execucao, coletado, "13000", "8000")
    execucao, coletado = _ciclo(100_000)
    _bruto(execucao, coletado, "14000", "8000")
    db.session.commit()


def _referencia(*, linha=None):
    """Implementação ingênua, sem SQL de otimização: maior (coletado_em, id) válido
    de cada veículo na janela; filtro de linha aplicado depois da escolha."""
    desde = AGORA - posicoes.JANELA_CONSULTA
    escolhidos = {}
    for r in RegistroBrutoGPS.query.all():
        coletado = r.coletado_em.replace(tzinfo=timezone.utc) if r.coletado_em.tzinfo is None else r.coletado_em
        if None in (r.veiculo_prefixo, r.latitude, r.longitude, r.horario_gps):
            continue
        if not desde <= coletado <= AGORA:
            continue
        atual = escolhidos.get(r.prefixo_origem)
        if atual is None or (coletado, r.id) > atual[0]:
            escolhidos[r.prefixo_origem] = ((coletado, r.id), r)
    saida = []
    for prefixo in sorted(escolhidos):
        (coletado, _), r = escolhidos[prefixo]
        if linha is not None and r.linha_origem != linha:
            continue
        saida.append((prefixo, coletado, r.latitude, r.longitude, r.linha_origem))
    return saida


def _utc(valor):
    instante = datetime.fromisoformat(valor)
    return instante.replace(tzinfo=timezone.utc) if instante.tzinfo is None else instante


def _resumo(resposta):
    return [(v["prefixo"], _utc(v["coletado_em"]), v["latitude"], v["longitude"],
             v["linha"]["codigo_olho_vivo"]) for v in resposta["veiculos"]]


@pytest.fixture
def consultas_iteradas(monkeypatch):
    """Guarda cada Query efetivamente executada por iteração (a consulta final)."""
    from sqlalchemy.orm import Query

    capturadas = []
    original = Query.__iter__

    def iterar(self):
        capturadas.append(self)
        return original(self)

    monkeypatch.setattr(Query, "__iter__", iterar)
    return capturadas


def test_indice_da_dica_existe_no_modelo_com_prefixo_e_instante():
    indices = {i.name: [c.name for c in i.columns] for i in RegistroBrutoGPS.__table__.indexes}
    assert indices[INDICE_ULTIMA_POSICAO] == ["prefixo_origem", "coletado_em"]


def test_dica_so_no_dialeto_mysql_e_na_subconsulta_por_veiculo(app, consultas_iteradas):
    _massa()
    sqlite = []
    event.listen(db.engine, "before_cursor_execute", lambda c, cu, s, p, ctx, m: sqlite.append(s))
    ultimas_posicoes(agora=AGORA)

    assert sqlite and not any("FORCE INDEX" in s for s in sqlite)  # SQLite ignora a dica
    assert len(consultas_iteradas) == 1
    sql_mysql = str(consultas_iteradas[0].statement.compile(dialect=mysql.dialect()))
    assert sql_mysql.count(DICA) == 1
    assert f"FROM registros_gps AS registros_gps_1 {DICA}" in sql_mysql  # alias da subconsulta
    assert "FROM veiculos" in sql_mysql and f"veiculos {DICA}" not in sql_mysql


def test_modo_ultima_coleta_nao_recebe_dica(app, consultas_iteradas):
    _massa()
    ultimas_posicoes(agora=AGORA, ultima_coleta=True)
    assert len(consultas_iteradas) == 1
    assert DICA not in str(consultas_iteradas[0].statement.compile(dialect=mysql.dialect()))


def test_consulta_padrao_equivale_a_referencia(app):
    _massa()
    resposta = ultimas_posicoes(agora=AGORA)
    assert _resumo(resposta) == _referencia()
    veiculos = {v["prefixo"]: v for v in resposta["veiculos"]}
    assert veiculos["12000"]["latitude"] == -23.2          # empate: maior id
    assert veiculos["11000"]["linha"]["codigo_olho_vivo"] != "999"  # sem horário GPS não vence
    assert "14000" not in veiculos                          # fora da janela de 24 h
    assert resposta["total"] == len(_referencia())


def test_filtro_por_linha_equivale_a_referencia(app):
    _massa()
    for linha in ("718", "8000", "inexistente"):
        resposta = ultimas_posicoes(agora=AGORA, linha=linha)
        assert _resumo(resposta) == _referencia(linha=linha)
        assert all(v["linha"]["codigo_olho_vivo"] == linha for v in resposta["veiculos"])


def test_modo_ultima_coleta_continua_lendo_o_ultimo_ciclo(app):
    _massa()
    resposta = ultimas_posicoes(agora=AGORA, ultima_coleta=True)
    prefixos = {v["prefixo"] for v in resposta["veiculos"]}
    # Último ciclo com posições (10 s) e os 60 s anteriores (20 s e 45 s).
    assert prefixos == {"12000", *(f"{11000 + i}" for i in range(6))}
    assert all(v["recente"] for v in resposta["veiculos"])


def test_sem_veiculos_recentes_mantem_posicoes_antigas_marcadas(app):
    execucao, coletado = _ciclo(5_000)
    _bruto(execucao, coletado, "13000", "8000")
    db.session.commit()
    resposta = ultimas_posicoes(agora=AGORA)
    assert resposta["total"] == 1
    assert resposta["veiculos"][0]["recente"] is False
    assert resposta["veiculos"][0]["idade_segundos"] == 5_000


def test_sem_posicoes_na_janela_responde_vazio(app):
    execucao, coletado = _ciclo(100_000)
    _bruto(execucao, coletado, "14000", "8000")
    db.session.commit()
    for kwargs in ({}, {"linha": "8000"}, {"ultima_coleta": True}):
        resposta = ultimas_posicoes(agora=AGORA, **kwargs)
        assert resposta["total"] == 0 and resposta["veiculos"] == []
