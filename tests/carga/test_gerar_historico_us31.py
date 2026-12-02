"""US31-T02A/T02B: lote pequeno do gerador de histórico com chaves estrangeiras habilitadas.

SQLite em arquivo temporário com ``PRAGMA foreign_keys=ON`` (padrão). O mesmo teste roda no
MySQL local isolado com ``US31_MYSQL_TEST_URL=mysql+pymysql://...@127.0.0.1/us31_teste_*``.
"""
import hashlib
import json
import os

import pytest
from sqlalchemy import event, text

from app import create_app, db
from scripts.gerar_historico import Parametros, gerar

LOTE = Parametros(dias=0.25, veiculos=30, linhas=5, lacunas_por_dia=2, duracao_lacuna_min=20, semente=31)
# Contagens esperadas registradas para este lote (recriar com os mesmos parâmetros dá o mesmo).
# Indicadores: 24 janelas × 2 sentidos × (5 linhas × 2 tipos + 4 linhas × 3 paradas × 5 tipos) = 3.360.
ESPERADO = {"versoes_gtfs": 1, "linhas": 5, "veiculos": 30, "paradas": 12, "execucoes_coleta": 720,
            "lacunas_coleta": 2, "indicadores_operacionais": 3360, "verificacoes_saude": 720}


def _app(url, tmp_path):
    aplicacao = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": url, "MYSQL_SSL_CA": None})
    aplicacao.instance_path = str(tmp_path)
    return aplicacao


@pytest.fixture(params=["sqlite", "mysql"])
def base(request, tmp_path):
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'historico.db'}"
    else:
        url = os.getenv("US31_MYSQL_TEST_URL")
        if not url or "/us31_teste" not in url:
            pytest.skip("MySQL opt-in: defina US31_MYSQL_TEST_URL (base us31_teste_*)")
        request.getfixturevalue("monkeypatch").setenv("US31_BASE_DESCARTAVEL", url.rsplit("/", 1)[1].split("?")[0])
    aplicacao = _app(url, tmp_path)
    with aplicacao.app_context():
        if request.param == "sqlite":
            event.listen(db.engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
        db.drop_all()
        db.create_all()
        yield request.param
        db.session.remove()
        if request.param == "mysql":
            db.drop_all()
        db.engine.dispose()


def _conteudo():
    """Hash de todas as linhas geradas, em ordem estável (prova de que o lote é recriável)."""
    digest = hashlib.sha256()
    with db.engine.connect() as c:
        for tabela, ordem in (("execucoes_coleta", "id"), ("lacunas_coleta", "id"), ("registros_gps", "id"),
                              ("observacoes_tratadas", "id"), ("indicadores_operacionais", "id"),
                              ("verificacoes_saude", "id")):
            for linha in c.execute(text(f"SELECT * FROM {tabela} ORDER BY {ordem}")):
                digest.update(json.dumps([str(v) for v in linha]).encode())
    return digest.hexdigest()


def test_lote_respeita_relacoes_e_contagens(base):
    manifesto = gerar(db.engine, LOTE, permitir=True)
    c = manifesto["contagens"]
    assert {k: c[k] for k in ESPERADO} == ESPERADO
    with db.engine.connect() as cx:
        for tabela, n in c.items():
            assert cx.execute(text(f"SELECT COUNT(*) FROM {tabela}")).scalar() == n, tabela
        if base == "sqlite":
            assert cx.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        # Lacunas: ciclos FALHA, sem nenhum bruto (o intervalo sem cobertura não é preenchido).
        falhas = cx.execute(text("SELECT COUNT(*) FROM execucoes_coleta WHERE lacuna_id IS NOT NULL")).scalar()
        assert falhas > 0 and cx.execute(text(
            "SELECT COUNT(*) FROM registros_gps r JOIN execucoes_coleta e ON e.id = r.execucao_id "
            "WHERE e.lacuna_id IS NOT NULL")).scalar() == 0
        # Cada bruto tem exatamente uma observação tratada, ligada à linha versionada.
        assert cx.execute(text("SELECT COUNT(*) FROM registros_gps r LEFT JOIN observacoes_tratadas o "
                               "ON o.bruto_id = r.id WHERE o.id IS NULL")).scalar() == 0
        # Novos ÷ recebidos perto do medido na coleta real (≈ 0,70).
        recebidos, novos = cx.execute(text("SELECT SUM(recebidos), SUM(novos_persistidos) FROM execucoes_coleta "
                                           "WHERE estado = 'OK'")).one()
        assert 0.65 < novos / recebidos < 0.75
        # Marcado como sintético em toda parte.
        assert cx.execute(text("SELECT COUNT(DISTINCT versao_conjunto) FROM indicadores_operacionais")).scalar() == 1
        assert cx.execute(text("SELECT COUNT(*) FROM observacoes_tratadas WHERE versao_correspondencia "
                               "<> 'sintetico-us31-v1'")).scalar() == 0
    assert manifesto["sintetico"] is True and manifesto["ids_brutos"][1] - manifesto["ids_brutos"][0] + 1 == c["registros_gps"]


def test_mesma_semente_recria_exatamente_o_mesmo_lote(base, tmp_path):
    primeiro = gerar(db.engine, LOTE, permitir=True)
    conteudo = _conteudo()
    db.drop_all()
    db.create_all()
    segundo = gerar(db.engine, LOTE, permitir=True)
    assert (segundo["contagens"], segundo["hash_parametros"]) == (primeiro["contagens"], primeiro["hash_parametros"])
    assert _conteudo() == conteudo


def test_conferencia_aprova_o_lote_e_aponta_o_que_diverge(base):
    from scripts.gerar_historico import conferir

    manifesto = gerar(db.engine, LOTE, permitir=True)
    conferencia = conferir(db.engine, manifesto)
    assert conferencia["ok"], {k: v for k, v in conferencia["itens"].items() if not v["ok"]}
    with db.engine.begin() as cx:  # uma observação sem a marca sintética: a conferência acusa
        alvo = cx.execute(text("SELECT MIN(id) FROM observacoes_tratadas")).scalar()
        cx.execute(text("UPDATE observacoes_tratadas SET versao_correspondencia = 'real' WHERE id = :i"), {"i": alvo})
    itens = conferir(db.engine, manifesto)["itens"]
    assert not itens["sintetico.tratadas_fora_da_versao"]["ok"] and itens["contagem.registros_gps"]["ok"]


def test_recusa_mysql_sem_permissao_ou_remoto():
    from sqlalchemy import create_engine

    with pytest.raises(ValueError):
        gerar(create_engine("mysql+pymysql://u:p@127.0.0.1/us31_x"), LOTE)
    with pytest.raises(ValueError):
        gerar(create_engine("mysql+pymysql://u:p@banco.aivencloud.com/sptrans_dev"), LOTE, permitir=True)


# --- Revisão US31-T02A: lotes, perfil horário, lacunas, estimativa e reprodução ----------------

def test_lote_pequeno_nao_muda_o_conteudo_e_conferencia_ampliada_aprova(base):
    """Gravar em lotes de 50 linhas (memória limitada) dá exatamente o mesmo lote de 5000."""
    from dataclasses import replace

    from scripts.gerar_historico import conferir, impressao_digital

    manifesto = gerar(db.engine, replace(LOTE, lote=50), permitir=True)
    digital = impressao_digital(db.engine)
    conferencia = conferir(db.engine, manifesto)
    assert conferencia["ok"], {k: v for k, v in conferencia["itens"].items() if not v["ok"]}
    for chave in ("unicidade.prefixo_horario_repetido", "relacao.lacunas_sobrepostas",
                  "relacao.ciclo_falha_sem_lacuna", "contagem.novos_persistidos_igual_brutos"):
        assert chave in conferencia["itens"]
    db.drop_all()
    db.create_all()
    assert gerar(db.engine, LOTE, permitir=True)["contagens"] == manifesto["contagens"]
    assert impressao_digital(db.engine) == digital


def test_perfil_horario_medido_e_lacunas_sem_sobreposicao():
    import random
    from datetime import datetime, timezone

    from scripts.gerar_historico import PERFIL_HORARIO_MAIO_2026, _ciclos_do_dia, ativos

    p = Parametros(veiculos=1000)
    madrugada = datetime(2021, 12, 1, 5, 0, tzinfo=timezone.utc)   # 02:00 em São Paulo
    pico = datetime(2021, 12, 1, 11, 0, tzinfo=timezone.utc)       # 08:00 em São Paulo
    assert (ativos(p, madrugada), ativos(p, pico)) == (107, 1000)
    assert ativos(Parametros(veiculos=1000, perfil_horario=None), madrugada) == 1000
    assert max(PERFIL_HORARIO_MAIO_2026) == 1.0 and len(PERFIL_HORARIO_MAIO_2026) == 24
    dia = datetime(2021, 12, 1, 3, tzinfo=timezone.utc)
    for semente in range(50):  # muitas lacunas longas num dia: nunca se sobrepõem
        _, lacunas = _ciclos_do_dia(Parametros(lacunas_por_dia=8, duracao_lacuna_min=180), dia,
                                    dia.replace(day=2), random.Random(semente))
        assert all(a[2] <= b[1] for a, b in zip(lacunas, lacunas[1:]))
        assert len({lid for lid, *_ in lacunas}) == len(lacunas)


def test_estimativa_antecipa_o_lote_sem_gravar(base):
    from scripts.gerar_historico import estimar

    previsto = estimar(LOTE)
    real = gerar(db.engine, LOTE, permitir=True)["contagens"]
    assert previsto["ciclos"] == real["execucoes_coleta"]
    assert previsto["indicadores_operacionais"] == real["indicadores_operacionais"]
    assert abs(previsto["registros_gps"] - real["registros_gps"]) / real["registros_gps"] < 0.15


# --- US31-T02B: retomada, proteção da base, qualidade das lacunas e limite de disco ----------

def test_retomada_apos_interrupcao_nao_duplica_e_reproduz_o_lote_continuo(base):
    """Interrompido após o 1º dia, o lote retomado é idêntico ao gerado sem interrupção."""
    from dataclasses import replace

    from scripts.gerar_historico import conferir, impressao_digital

    tres_dias = replace(LOTE, dias=3, veiculos=6, linhas_com_parada=1)
    continuo = gerar(db.engine, tres_dias, permitir=True)
    digital = impressao_digital(db.engine)
    db.drop_all()
    db.create_all()

    class Interrupcao(Exception):
        pass

    def parar_no_primeiro(dia, contagens):
        raise Interrupcao

    with pytest.raises(Interrupcao):
        gerar(db.engine, tres_dias, permitir=True, ao_dia=parar_no_primeiro)
    with pytest.raises(ValueError, match="retomar"):
        gerar(db.engine, tres_dias, permitir=True)  # sem --retomar não regrava nada
    retomado = gerar(db.engine, tres_dias, permitir=True, retomar=True)
    assert (retomado["dias_ja_presentes"], retomado["dias_gerados_nesta_execucao"]) == (1, 2)
    assert retomado["contagens"] == continuo["contagens"] and retomado["ids_brutos"] == continuo["ids_brutos"]
    assert impressao_digital(db.engine) == digital
    assert conferir(db.engine, retomado)["ok"]
    # Retomar um lote já concluído não grava nada novo.
    assert gerar(db.engine, tres_dias, permitir=True, retomar=True)["contagens"] == continuo["contagens"]


def test_retomada_recusa_base_de_outra_semente(base):
    from dataclasses import replace

    gerar(db.engine, LOTE, permitir=True)
    with pytest.raises(ValueError, match="outro lote"):
        gerar(db.engine, replace(LOTE, semente=99), permitir=True, retomar=True)


def test_lacunas_aparecem_na_qualidade_dos_indicadores_da_janela(base):
    gerar(db.engine, LOTE, permitir=True)
    with db.engine.connect() as cx:
        lacunas = cx.execute(text("SELECT COUNT(*) FROM lacunas_coleta")).scalar()
        linhas = cx.execute(text("SELECT qualidade FROM indicadores_operacionais WHERE parada_codigo IS NULL "
                                 "AND linha_codigo = '8000-31' AND sentido = '0' "
                                 "AND indicador = 'CUMPRIMENTO_VIAGENS'")).scalars().all()
    blocos = [(json.loads(q) if isinstance(q, str) else q)["falhas_coleta"] for q in linhas]
    afetadas = [b for b in blocos if b["falhas"]]
    assert lacunas and afetadas and all(b["lacunas"] for b in afetadas)
    assert {b["situacao"] for b in afetadas} <= {"INCOMPLETA", "COM_FALHAS", "SEM_DADOS"}
    assert all(b["situacao"] == "COMPLETA" for b in blocos if not b["falhas"])


def test_protecao_recusa_base_compartilhada_ou_sem_confirmacao(monkeypatch):
    from sqlalchemy import create_engine

    from scripts.gerar_historico import exigir_base_descartavel

    for url in ("mysql+pymysql://u:p@marrom.aivencloud.com:3306/us31_historico",   # remota
                "mysql+pymysql://u:p@127.0.0.1:33306/sptrans_dev",                  # túnel para a base real
                "mysql+pymysql://u:p@127.0.0.1:3306/sptrans_test"):                 # schema compartilhado
        with pytest.raises(ValueError):
            exigir_base_descartavel(create_engine(url), permitir=True)
    monkeypatch.delenv("US31_BASE_DESCARTAVEL", raising=False)
    with pytest.raises(ValueError, match="US31_BASE_DESCARTAVEL"):
        exigir_base_descartavel(create_engine("mysql+pymysql://u:p@127.0.0.1/us31_historico"), permitir=True)
    monkeypatch.setenv("US31_BASE_DESCARTAVEL", "us31_outra")
    with pytest.raises(ValueError, match="US31_BASE_DESCARTAVEL"):
        exigir_base_descartavel(create_engine("mysql+pymysql://u:p@127.0.0.1/us31_historico"), permitir=True)


def test_protecao_recusa_base_com_dados_reais(base):
    """Uma linha real na base: o gerador recusa (nunca mistura massa sintética com dados reais)."""
    from scripts.gerar_historico import exigir_base_descartavel

    gerar(db.engine, LOTE, permitir=True)
    with db.engine.begin() as cx:
        gtfs = cx.execute(text("SELECT id FROM versoes_gtfs")).scalar()
        cx.execute(text("INSERT INTO linhas (versao_gtfs_id, codigo, nome) VALUES (:g, '875A-10', 'Perdizes')"),
                   {"g": gtfs})
    with pytest.raises(ValueError, match="não sintéticos"):
        exigir_base_descartavel(db.engine, permitir=True)


def test_escala_calibrada_e_estimada_e_recusada_sem_disco():
    """Cinco anos no volume da US31-T01 (≈ 26 bilhões de posições) não cabem: a geração é recusada."""
    from scripts import gerar_historico as g

    estimativa = g.estimar(Parametros(**g.ESCALA_CALIBRADA))
    assert 25e9 < estimativa["registros_gps"] < 27.5e9  # US31-T01: 26,1 bilhões em 1.826 dias
    assert estimativa["registros_gps_gb"] > 8000 and estimativa["gb_com_margem"] > 10000
    recursos, motivo = g.capacidade(estimativa, 338.0)
    assert motivo and recursos["limite_gb"] == 338.0
    assert g.capacidade(estimativa, None)[1]                       # disco desconhecido: recusa
    assert g.capacidade(g.estimar(LOTE), 338.0, max_gb=50)[1] is None


def test_processos_paralelos_gravam_o_mesmo_conteudo(base):
    """Dias gerados em paralelo (MySQL) têm o mesmo conteúdo de um processo só."""
    from dataclasses import replace

    from scripts.gerar_historico import impressao_digital

    if base != "mysql":
        pytest.skip("paralelismo é para MySQL (SQLite em arquivo serializa as escritas)")
    quatro = replace(LOTE, dias=4, veiculos=6, linhas_com_parada=1)
    sequencial = gerar(db.engine, quatro, permitir=True)
    digital = impressao_digital(db.engine)
    db.drop_all()
    db.create_all()
    paralelo = gerar(db.engine, quatro, permitir=True, processos=3)
    assert paralelo["contagens"] == sequencial["contagens"] and paralelo["ids_brutos"] == sequencial["ids_brutos"]
    assert impressao_digital(db.engine) == digital
