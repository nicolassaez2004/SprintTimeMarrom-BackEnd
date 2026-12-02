"""US31-T04A: a consulta dos ciclos não OK do painel de saúde usa o índice de cobertura no MySQL.

Sem a dica, o MySQL 8 varria toda ``execucoes_coleta`` a cada GET /api/saude (492 mil linhas para
devolver 620, num histórico de 171 dias; ensaio US31-T03). A resposta não muda: o teste MySQL
opt-in compara, mês a mês, o resultado com e sem a dica.
"""
from datetime import datetime, timedelta, timezone
import os

import pytest
from sqlalchemy.dialects import mysql, sqlite

from app import create_app, db
from app.monitoramento import sucesso_coleta

UTC = timezone.utc


def _sql_das_falhas(app, dialeto, monkeypatch):
    capturadas = []
    original = db.session.execute

    def capturar(instrucao, *a, **k):
        capturadas.append(str(instrucao.compile(dialect=dialeto)))
        return original(instrucao, *a, **k)

    with app.app_context():
        db.create_all()
        monkeypatch.setattr(db.session, "execute", capturar)
        inicio = datetime(2026, 11, 1, 3, tzinfo=UTC)
        sucesso_coleta.taxa_coleta(inicio, inicio + timedelta(days=30), 30)
    return [s for s in capturadas if "erro" in s and "count" not in s.lower()]


@pytest.fixture
def app():
    return create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://"})


def test_mysql_recebe_force_index_e_sqlite_nao(app, monkeypatch):
    assert "FORCE INDEX (ix_execucoes_coleta_saude)" in _sql_das_falhas(app, mysql.dialect(), monkeypatch)[0]
    assert "FORCE INDEX" not in _sql_das_falhas(app, sqlite.dialect(), monkeypatch)[0]


def test_resposta_identica_com_e_sem_dica_no_mysql(monkeypatch):
    """Opt-in: ``US31_HISTORICO_MYSQL_URL`` com a massa da US31-T02B (só leitura)."""
    url = os.getenv("US31_HISTORICO_MYSQL_URL")
    if not url or "/us31_" not in url:
        pytest.skip("defina US31_HISTORICO_MYSQL_URL (base us31_*)")
    aplicacao = create_app({"SQLALCHEMY_DATABASE_URI": url, "MYSQL_SSL_CA": None})
    with aplicacao.app_context():
        primeiro = db.session.execute(db.text("SELECT MIN(iniciada_em) FROM execucoes_coleta")).scalar()
        meses = []
        inicio = datetime(primeiro.year, primeiro.month, 1, 3, tzinfo=UTC)
        for _ in range(6):
            fim = (inicio + timedelta(days=32)).replace(day=1)
            meses.append((inicio, fim))
            inicio = fim
        com = [sucesso_coleta.taxa_coleta(a, b, 30) for a, b in meses]
        from sqlalchemy.sql.selectable import Select

        monkeypatch.setattr(Select, "with_hint", lambda self, *a, **k: self)  # mesmo SQL, sem a dica
        sem = [sucesso_coleta.taxa_coleta(a, b, 30) for a, b in meses]
    assert com == sem and any(m["falhas_fonte_excluidas"] for m in com)
