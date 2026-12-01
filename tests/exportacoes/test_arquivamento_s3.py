"""US09/US32: arquivamento do Parquet diário no S3 (cliente S3 falso, SQLite efêmero).

O falso cliente reproduz a semântica do S3 usada pelo arquivamento: escrita
condicional (If-None-Match: * → 412), validação do x-amz-checksum-sha256 no
recebimento (BadDigest) e checksum FULL_OBJECT no HeadObject.
"""

import base64
import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from app import create_app, db
from app.config import Config, ler_booleano
from app.core import lote
from app.exportacoes import arquivamento
from app.exportacoes.arquivamento import (
    ArquivamentoParcial,
    ArquivamentoRecusado,
    arquivar_brutos_s3,
    arquivar_dia,
    arquivar_pendentes,
    chave_base,
    dias_pendentes,
    situacao_conferencia,
)
from app.exportacoes.parquet import FUSO, _exportar, nome_arquivo
from app.integrations.s3 import (
    ConfiguracaoS3Invalida,
    IntegridadeRemotaFalhou,
    ObjetoDivergente,
    S3Client,
)
from app.models import ExecucaoColeta, LacunaColeta, RegistroBrutoGPS
from app.storage import hash_arquivo

UTC = timezone.utc
DIA = date(2026, 11, 24)
BUCKET = "bucket-de-teste"
PREFIXO = "testes/unidade"


def sp(*args):
    return datetime(*args, tzinfo=FUSO).astimezone(UTC)


DEPOIS = sp(2026, 11, 25, 12)


def relogio(instante=DEPOIS):
    return lambda: instante


def _erro(codigo, status):
    return ClientError({"Error": {"Code": codigo, "Message": codigo},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "Operacao")


class _Corpo:
    def __init__(self, dados):
        self._dados = dados

    def read(self):
        return self._dados

    def iter_chunks(self, tamanho):
        for i in range(0, len(self._dados), tamanho):
            yield self._dados[i:i + tamanho]


class FalsoBoto:
    """Subconjunto do cliente boto3 do S3, em memória."""

    def __init__(self):
        self.objetos = {}
        self.chamadas = []
        self.corpos = []
        self.falhar_put = {}       # trecho da chave -> quantidade de falhas a simular
        self.checksum_errado = set()

    def put_object(self, *, Bucket, Key, Body, ContentLength, ContentType, ChecksumSHA256,
                   Metadata, IfNoneMatch):
        self.chamadas.append(("put", Key))
        self.corpos.append((Key, type(Body).__name__))
        assert Bucket == BUCKET and IfNoneMatch == "*"
        for trecho, restantes in self.falhar_put.items():
            if trecho in Key and restantes:
                self.falhar_put[trecho] -= 1
                raise _erro("InternalError", 500)
        dados = Body.read()
        assert len(dados) == ContentLength
        if base64.b64encode(hashlib.sha256(dados).digest()).decode() != ChecksumSHA256:
            raise _erro("BadDigest", 400)
        if Key in self.objetos:
            raise _erro("PreconditionFailed", 412)
        self.objetos[Key] = {"dados": dados, "tipo": ContentType, "meta": Metadata}
        return {}

    def head_object(self, *, Bucket, Key, ChecksumMode):
        self.chamadas.append(("head", Key))
        assert ChecksumMode == "ENABLED"
        if Key not in self.objetos:
            raise _erro("404", 404)
        dados = self.objetos[Key]["dados"]
        digest = hashlib.sha256(dados + (b"x" if Key in self.checksum_errado else b"")).digest()
        return {"ContentLength": len(dados), "ChecksumSHA256": base64.b64encode(digest).decode(),
                "ChecksumType": "FULL_OBJECT"}

    def get_object(self, *, Bucket, Key):
        self.chamadas.append(("get", Key))
        dados = self.objetos[Key]["dados"]
        return {"Body": _Corpo(dados), "ContentLength": len(dados)}

    def get_paginator(self, nome):
        falso = self

        class Paginador:
            def paginate(self, *, Bucket, Prefix):
                falso.chamadas.append(("list", Prefix))
                yield {"Contents": [{"Key": k} for k in sorted(falso.objetos) if k.startswith(Prefix)]}
        return Paginador()

    def puts(self):
        return [k for op, k in self.chamadas if op == "put"]


def _lacuna(id, inicio, fim, causa="OperationalError"):
    db.session.add(LacunaColeta(id=id, inicio=inicio, fim=fim, causa=causa, fonte="OLHO_VIVO",
                                aberta_fonte="OLHO_VIVO" if fim is None else None))


def _ciclo(instante, prefixos, *, finalizada=None, deslocamento=0):
    execucao = ExecucaoColeta(prevista_em=instante, iniciada_em=instante, estado="OK",
                              finalizada_em=finalizada or instante + timedelta(seconds=9),
                              recebidos=len(prefixos), novos_persistidos=len(prefixos),
                              confirmada_em=finalizada or instante + timedelta(seconds=9))
    db.session.add(execucao)
    db.session.flush()
    for prefixo in prefixos:
        db.session.add(RegistroBrutoGPS(
            execucao_id=execucao.id, prefixo_origem=prefixo, linha_origem="718", sentido_origem="1",
            latitude=-23.55 - deslocamento / 1000, longitude=-46.63,
            horario_gps=instante - timedelta(seconds=4), coletado_em=instante + timedelta(microseconds=123),
            payload={"p": prefixo, "i": deslocamento}))
    return execucao


@pytest.fixture
def pasta(tmp_path):
    return tmp_path / "exportacoes"


@pytest.fixture
def app(pasta):
    aplicacao = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://", "MYSQL_SSL_CA": None,
                            "EXPORTACOES_DIR": str(pasta), "S3_ARQUIVAMENTO_HABILITADO": True,
                            "S3_BUCKET": BUCKET, "S3_PREFIXO": PREFIXO})
    with aplicacao.app_context():
        db.create_all()
        _lacuna("lacuna-24-11", sp(2026, 11, 24, 9, 5), sp(2026, 11, 24, 14, 42))
        for i, instante in enumerate((sp(2026, 11, 24, 8, 0), sp(2026, 11, 24, 8, 0, 30), sp(2026, 11, 24, 15, 0))):
            _ciclo(instante, ("11001", "22002"), deslocamento=i)
        db.session.commit()
        yield aplicacao
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def falso():
    return FalsoBoto()


@pytest.fixture
def s3(falso):
    return S3Client(BUCKET, cliente=falso)


def _manifestos(falso, dia=DIA):
    """{chave: manifesto} de todos os manifestos do dia."""
    return {k: json.loads(v["dados"]) for k, v in falso.objetos.items()
            if f"dia={dia.isoformat()}/" in k and "/manifesto-" in k}


def _unico_manifesto(falso, dia=DIA):
    (manifesto,) = _manifestos(falso, dia).values()
    return manifesto


def _objeto(manifesto, papel):
    return next(o for o in manifesto["objetos"] if o["papel"] == papel)


# --- Configuração e processos em lote ----------------------------------------------

def test_integracao_desabilitada_por_padrao_e_sem_credenciais_na_configuracao():
    assert Config.S3_ARQUIVAMENTO_HABILITADO is False
    assert not any("ACCESS_KEY" in nome or "SECRET" in nome for nome in vars(Config) if nome.startswith("S3_"))
    assert ler_booleano("") is False and ler_booleano("true") is True and ler_booleano("sim") is True
    with pytest.raises(ValueError):
        ler_booleano("talvez")


def test_tarefa_periodica_nao_faz_nada_quando_desabilitada(app, monkeypatch):
    app.config["S3_ARQUIVAMENTO_HABILITADO"] = False
    monkeypatch.setattr(arquivamento, "S3Client", lambda *a, **k: pytest.fail("não deve criar cliente S3"))
    assert arquivar_brutos_s3(DEPOIS) is None


def test_cliente_exige_integracao_habilitada_e_bucket(app):
    app.config["S3_ARQUIVAMENTO_HABILITADO"] = False
    with pytest.raises(ConfiguracaoS3Invalida):
        S3Client.da_configuracao(app.config)
    with pytest.raises(ConfiguracaoS3Invalida):
        S3Client(None)


def test_cliente_real_usa_cadeia_padrao_sem_chaves(monkeypatch):
    capturado = {}

    class Sessao:
        def client(self, servico, **kwargs):
            capturado.update(kwargs, servico=servico)
            return object()

    import boto3
    monkeypatch.setattr(boto3.session, "Session", Sessao)
    S3Client(BUCKET, regiao="us-east-2", tentativas=7)
    assert capturado["servico"] == "s3" and capturado["region_name"] == "us-east-2"
    assert not any("key" in nome.lower() or "token" in nome.lower() for nome in capturado)
    assert capturado["config"].retries == {"max_attempts": 7, "mode": "standard"}


def test_opcoes_de_lote_so_para_mysql_e_preservam_valores_explicitos():
    mysql = "mysql+pymysql://u:s@127.0.0.1:3306/b"
    opcoes = lote.opcoes_engine_lote(mysql)
    assert opcoes["connect_args"]["init_command"] == "SET SESSION max_execution_time=0"
    assert opcoes["connect_args"]["read_timeout"] == 600 and opcoes["pool_pre_ping"] is True
    explicitas = lote.opcoes_engine_lote(mysql, {"connect_args": {"read_timeout": 30}})
    assert explicitas["connect_args"]["read_timeout"] == 30
    assert lote.opcoes_engine_lote("sqlite://") is None
    assert lote.opcoes_engine_lote("sqlite://", {"echo": True}) == {"echo": True}


def test_criar_app_lote_aplica_timeouts_no_mysql_e_nada_no_sqlite(monkeypatch):
    app_mysql = lote.criar_app_lote({"SQLALCHEMY_DATABASE_URI": "mysql+pymysql://u:s@127.0.0.1:1/b",
                                     "MYSQL_SSL_CA": None})
    args = app_mysql.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]
    assert args["init_command"] == "SET SESSION max_execution_time=0" and args["read_timeout"] == 600
    app_sqlite = lote.criar_app_lote({"SQLALCHEMY_DATABASE_URI": "sqlite://"})
    assert "connect_args" not in (app_sqlite.config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})


def test_app_padrao_da_api_mantem_o_limite_de_15_s():
    api = create_app({"SQLALCHEMY_DATABASE_URI": "mysql+pymysql://u:s@127.0.0.1:1/b", "MYSQL_SSL_CA": None})
    opcoes = api.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]
    assert opcoes["init_command"] == "SET SESSION max_execution_time=15000" and opcoes["read_timeout"] == 15


def test_tarefas_conferencia_e_cli_usam_o_mesmo_app_de_lote(app, monkeypatch):
    from app.tarefas import __main__ as tarefas
    from scripts import conferir_parquet
    assert tarefas.criar_app_lote is lote.criar_app_lote
    assert conferir_parquet.criar_app_lote is lote.criar_app_lote
    assert arquivamento.criar_app_lote is lote.criar_app_lote


def test_cli_falha_sem_vazar_detalhes_quando_desabilitado(app, monkeypatch, capsys):
    app.config["S3_ARQUIVAMENTO_HABILITADO"] = False
    monkeypatch.setattr(arquivamento, "criar_app_lote", lambda: app)
    monkeypatch.setattr(arquivamento.db.engine, "dispose", lambda: None)
    assert arquivamento.main(["--data", "2026-11-24"]) == 1
    saida = json.loads(capsys.readouterr().out)
    assert saida["estado"] == "FALHA" and saida["tipo_erro"] == "ConfiguracaoS3Invalida"


# --- Arquivamento de um dia --------------------------------------------------------

def test_arquiva_parquet_recibo_conferencia_e_lacunas_com_manifesto_por_ultimo(app, pasta, falso, s3):
    resultado = arquivar_dia(DIA, s3=s3, relogio=relogio())
    caminho = pasta / nome_arquivo(DIA)
    digest, tamanho = hash_arquivo(caminho)
    base = chave_base(PREFIXO, DIA, digest)
    assert resultado["estado"] == "ARQUIVADO" and resultado["sha256"] == digest
    assert base == f"{PREFIXO}/brutos/registros_gps/ano=2026/mes=11/dia=2026-11-24/sha256={digest}"
    puts = falso.puts()
    assert puts[0] == f"{base}/registros_gps_2026-11-24.parquet"
    assert puts[-1] == resultado["manifesto"] and "/manifesto-" in puts[-1]   # manifesto por último
    assert {k.rsplit("/", 1)[1].split(".")[0] for k in puts[1:-1]} == {
        "registros_gps_2026-11-24", "conferencia-2026-11-24", "qualidade-coleta-2026-11-24"}
    assert falso.objetos[puts[0]]["dados"] == caminho.read_bytes()
    manifesto = _unico_manifesto(falso)
    assert manifesto["formato"] == "time-marrom-brutos-s3-v2" and manifesto["revisao_anterior"] is None
    assert (manifesto["parquet"]["sha256"], manifesto["parquet"]["tamanho_bytes"],
            manifesto["parquet"]["registros"]) == (digest, tamanho, 6)
    assert manifesto["licenca"] == "CC BY 4.0" and manifesto["fonte_url"].startswith("https://")
    for objeto in manifesto["objetos"]:
        assert hashlib.sha256(falso.objetos[objeto["chave"]]["dados"]).hexdigest() == objeto["sha256"]
    # US13/US29: a lacuna registrada do dia acompanha o arquivo, com início, fim e causa.
    registrada = next(l for l in manifesto["cobertura_coleta"]["lacunas"] if l["id"] == "lacuna-24-11")
    assert registrada["causa"] == "OperationalError" and registrada["estado"] == "ENCERRADA"
    assert registrada["inicio"] == sp(2026, 11, 24, 9, 5).isoformat()
    relatorio = json.loads(falso.objetos[_objeto(manifesto, "qualidade_coleta")["chave"]]["dados"])
    assert relatorio["dias"][0]["data"] == "2026-11-24" and relatorio["dias"][0]["lacunas"]
    recibo = falso.objetos[_objeto(manifesto, "recibo_publicacao")["chave"]]["dados"]
    assert recibo == caminho.with_suffix(".publicacao.json").read_bytes()
    local = json.loads((pasta / "arquivamento-2026-11-24.json").read_text())
    assert local["estado"] == "ARQUIVADO" and local["revisao"] == manifesto["revisao"]


def test_reexecucao_e_idempotente_sem_novos_envios(app, falso, s3):
    arquivar_dia(DIA, s3=s3, relogio=relogio())
    antes = len(falso.puts())
    # Outro horário: só o carimbo gerado_em do relatório muda; não é nova revisão.
    segundo = arquivar_dia(DIA, s3=s3, relogio=relogio(DEPOIS + timedelta(hours=3)))
    assert segundo["estado"] == "JA_ARQUIVADO" and len(falso.puts()) == antes


def test_falha_no_meio_nao_publica_manifesto_e_retomada_reaproveita_objetos(app, pasta, falso, s3):
    falso.falhar_put["qualidade-coleta-"] = 1
    with pytest.raises(Exception):
        arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert _manifestos(falso) == {}
    digest, _ = hash_arquivo(pasta / nome_arquivo(DIA))
    assert f"{chave_base(PREFIXO, DIA, digest)}/registros_gps_2026-11-24.parquet" in falso.objetos
    resultado = arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert resultado["estado"] == "ARQUIVADO" and resultado["sha256"] == digest
    assert _objeto(_unico_manifesto(falso), "parquet")["criado_nesta_execucao"] is False


def test_objeto_existente_com_outro_conteudo_nunca_e_sobrescrito(app, pasta, falso, s3):
    _exportar(pasta, DIA, relogio(), "NOVO_DIA")
    digest, _ = hash_arquivo(pasta / nome_arquivo(DIA))
    chave = f"{chave_base(PREFIXO, DIA, digest)}/registros_gps_2026-11-24.parquet"
    falso.objetos[chave] = {"dados": b"conteudo diferente", "tipo": "x", "meta": {}}
    with pytest.raises(ObjetoDivergente):
        arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert falso.objetos[chave]["dados"] == b"conteudo diferente"
    assert _manifestos(falso) == {}


def test_checksum_remoto_divergente_impede_o_manifesto(app, pasta, falso, s3):
    _exportar(pasta, DIA, relogio(), "NOVO_DIA")
    digest, _ = hash_arquivo(pasta / nome_arquivo(DIA))
    falso.checksum_errado.add(f"{chave_base(PREFIXO, DIA, digest)}/registros_gps_2026-11-24.parquet")
    with pytest.raises(IntegridadeRemotaFalhou):
        arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert _manifestos(falso) == {}


def test_dado_atrasado_gera_nova_pasta_sem_apagar_a_anterior(app, pasta, falso, s3):
    primeiro = arquivar_dia(DIA, s3=s3, relogio=relogio())
    objetos_antes = dict(falso.objetos)
    tarde = DEPOIS + timedelta(hours=1)
    _ciclo(sp(2026, 11, 24, 20), ("33003",), finalizada=tarde)   # US29: checkpoint reenviado
    db.session.commit()
    segundo = arquivar_dia(DIA, s3=s3, relogio=relogio(tarde + timedelta(minutes=5)))
    assert segundo["sha256"] != primeiro["sha256"] and segundo["regerado"] == "DADO_ATRASADO"
    assert {m["parquet"]["sha256"] for m in _manifestos(falso).values()} == {primeiro["sha256"], segundo["sha256"]}
    for chave, objeto in objetos_antes.items():
        assert falso.objetos[chave] == objeto        # revisão anterior intacta
    novo = _manifestos(falso)[segundo["manifesto"]]
    assert novo["parquet"]["registros"] == 7 and novo["motivo_revisao"] == "DADO_ATRASADO"


# --- Item 3: mesmo Parquet, metadados diferentes -------------------------------------

def test_lacuna_alterada_gera_revisao_de_metadados_sem_reconferir_nem_sobrescrever(app, falso, s3, monkeypatch):
    primeiro = arquivar_dia(DIA, s3=s3, relogio=relogio())
    objetos_antes = dict(falso.objetos)
    # Lacuna que cruzava a meia-noite e só foi encerrada depois do arquivamento.
    _lacuna("lacuna-noturna", sp(2026, 11, 24, 22, 0), sp(2026, 11, 25, 1, 0), "PROCESSO_INTERROMPIDO")
    db.session.commit()
    monkeypatch.setattr(arquivamento, "conferir_parquet",
                        lambda *a, **k: pytest.fail("mesmo Parquet e recibo: conferência reaproveitada"))
    segundo = arquivar_dia(DIA, s3=s3, relogio=relogio(DEPOIS + timedelta(hours=2)))
    assert segundo["estado"] == "ARQUIVADO" and segundo["sha256"] == primeiro["sha256"]
    assert segundo["manifesto"] != primeiro["manifesto"] and segundo["motivo_revisao"] == "METADADOS_ALTERADOS"
    for chave, objeto in objetos_antes.items():
        assert falso.objetos[chave] == objeto
    novo = _manifestos(falso)[segundo["manifesto"]]
    assert novo["revisao_anterior"] == primeiro["manifesto"]
    assert novo["conferencia"]["reutilizada_de"] == primeiro["manifesto"]
    assert _objeto(novo, "parquet")["criado_nesta_execucao"] is False
    assert _objeto(novo, "recibo_publicacao")["criado_nesta_execucao"] is False
    assert _objeto(novo, "qualidade_coleta")["criado_nesta_execucao"] is True
    assert any(l["id"] == "lacuna-noturna" for l in novo["cobertura_coleta"]["lacunas"])
    # Reexecução da nova revisão: idempotente.
    antes = len(falso.puts())
    assert arquivar_dia(DIA, s3=s3, relogio=relogio(DEPOIS + timedelta(hours=4)))["estado"] == "JA_ARQUIVADO"
    assert len(falso.puts()) == antes


def test_recibo_alterado_com_mesmo_parquet_gera_revisao_e_reconfere_o_prazo(app, pasta, falso, s3, monkeypatch):
    primeiro = arquivar_dia(DIA, s3=s3, relogio=relogio())
    recibo_caminho = (pasta / nome_arquivo(DIA)).with_suffix(".publicacao.json")
    recibo = json.loads(recibo_caminho.read_text())
    recibo["motivo"] = "REGISTRO_CORRIGIDO"           # mesmo sha256 do Parquet
    recibo_caminho.write_text(json.dumps(recibo))
    chamadas = []
    original = arquivamento.conferir_parquet
    monkeypatch.setattr(arquivamento, "conferir_parquet", lambda *a, **k: chamadas.append(1) or original(*a, **k))
    segundo = arquivar_dia(DIA, s3=s3, relogio=relogio(DEPOIS + timedelta(hours=1)))
    assert chamadas == [1] and segundo["sha256"] == primeiro["sha256"]
    assert segundo["manifesto"] != primeiro["manifesto"]
    manifestos = _manifestos(falso)
    recibos = {_objeto(m, "recibo_publicacao")["chave"] for m in manifestos.values()}
    assert len(recibos) == 2                          # chaves distintas: sem conflito
    assert manifestos[segundo["manifesto"]]["publicacao"]["motivo"] == "REGISTRO_CORRIGIDO"


def test_manifesto_concorrente_da_mesma_revisao_nao_e_erro(app, falso, s3, monkeypatch):
    arquivar_dia(DIA, s3=s3, relogio=relogio())
    chave = next(iter(_manifestos(falso)))
    original = falso.head_object

    def head_sem_manifesto(*, Bucket, Key, ChecksumMode):
        if Key == chave and not getattr(head_sem_manifesto, "usado", False):
            head_sem_manifesto.usado = True       # corrida: outro processo publicou depois da consulta
            raise _erro("404", 404)
        return original(Bucket=Bucket, Key=Key, ChecksumMode=ChecksumMode)
    falso.head_object = head_sem_manifesto
    assert arquivar_dia(DIA, s3=s3, relogio=relogio(DEPOIS + timedelta(minutes=5)))["estado"] == "ARQUIVADO"
    assert len(_manifestos(falso)) == 1


# --- Item 4: prazo versus integridade --------------------------------------------------

BASE_CONFERENCIA = {"conteudo_confere": True, "metadados_conferem": True, "sha256_arquivo": "h",
                    "registros_banco": 2, "registros_parquet": 2, "sha256_linhas_banco": "x",
                    "sha256_linhas_parquet": "x", "publicado_em": "2026-11-25T08:00:00+00:00",
                    "prazo_atendido": True, "aprovado": True}


@pytest.mark.parametrize("alteracao, esperado", [
    ({}, "APROVADO"),
    ({"prazo_atendido": False, "aprovado": False}, "INTEGRO_FORA_DO_PRAZO"),
    ({"conteudo_confere": False, "aprovado": False}, None),
    ({"metadados_conferem": False, "aprovado": False}, None),
    ({"sha256_arquivo": "outro"}, None),
    ({"registros_banco": 3}, None),
    ({"sha256_linhas_parquet": "y"}, None),
    ({"publicado_em": None, "prazo_atendido": None, "aprovado": False}, None),
])
def test_situacao_separa_atraso_de_divergencia_de_integridade(alteracao, esperado):
    assert situacao_conferencia({**BASE_CONFERENCIA, **alteracao}, "h") == esperado


def test_dia_publicado_com_atraso_e_arquivado_sem_mascarar_o_prazo(app, falso, s3):
    arquivar_dia(DIA, s3=s3, relogio=relogio())
    manifesto = _unico_manifesto(falso)
    assert manifesto["conferencia"]["situacao"] == "INTEGRO_FORA_DO_PRAZO"
    assert manifesto["conferencia"]["aprovado"] is False
    assert manifesto["publicacao"]["prazo_atendido"] is False
    assert manifesto["parquet"]["regerado_para_arquivar"] == "ARQUIVAMENTO_SEM_ARQUIVO"


@pytest.mark.parametrize("campo, valor", [
    ("conteudo_confere", False), ("metadados_conferem", False), ("publicado_em", None),
    ("sha256_linhas_parquet", "divergente"), ("registros_banco", 999),
])
def test_qualquer_divergencia_de_integridade_impede_o_manifesto(app, falso, s3, monkeypatch, campo, valor):
    original = arquivamento.conferir_parquet
    monkeypatch.setattr(arquivamento, "conferir_parquet",
                        lambda *a, **k: {**original(*a, **k), campo: valor})
    with pytest.raises(ArquivamentoRecusado):
        arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert _manifestos(falso) == {}
    assert not any("conferencia-" in k for k in falso.objetos)


def test_dia_nao_encerrado_ou_com_ciclo_em_andamento_e_recusado(app, falso, s3):
    with pytest.raises(ArquivamentoRecusado):
        arquivar_dia(DIA, s3=s3, relogio=relogio(sp(2026, 11, 25, 0, 5)))
    db.session.add(ExecucaoColeta(iniciada_em=sp(2026, 11, 24, 23, 59), estado="EM_ANDAMENTO"))
    db.session.commit()
    with pytest.raises(ArquivamentoRecusado):
        arquivar_dia(DIA, s3=s3, relogio=relogio())
    assert falso.chamadas == []


def test_envio_do_parquet_e_em_streaming_e_verificacao_completa_rele(app, falso, s3):
    arquivar_dia(DIA, s3=s3, relogio=relogio(), verificacao_completa=True)
    tipos = dict(falso.corpos)
    parquet = next(k for k in tipos if k.endswith(".parquet"))
    assert tipos[parquet] == "BufferedReader"     # arquivo aberto, não bytes em memória
    assert ("get", parquet) in falso.chamadas
    assert _unico_manifesto(falso)["verificacao_remota"]["releitura_completa"] is True


# --- Item 5: varredura de todos os dias encerrados ---------------------------------------

DEPOIS_DA_INTERRUPCAO = sp(2026, 12, 10, 12)     # 16 dias depois do último ciclo


def test_interrupcao_maior_que_sete_dias_arquiva_todos_os_dias_encerrados(app, pasta, falso, s3):
    pendentes = dias_pendentes(DEPOIS_DA_INTERRUPCAO, diretorio=pasta)
    assert pendentes[0] == date(2026, 12, 9) and pendentes[-1] == DIA and len(pendentes) == 16
    assert len(dias_pendentes(DEPOIS_DA_INTERRUPCAO, diretorio=pasta, completa=False)) == 7
    resultados = arquivar_pendentes(DEPOIS_DA_INTERRUPCAO, s3=s3, relogio=relogio(DEPOIS_DA_INTERRUPCAO))
    assert {r["data"] for r in resultados} == {(DIA + timedelta(days=i)).isoformat() for i in range(16)}
    assert _unico_manifesto(falso, DIA)["parquet"]["registros"] == 6        # dia com dados, há 16 dias
    vazio = _unico_manifesto(falso, date(2026, 11, 30))                    # dia sem coleta
    assert vazio["parquet"]["registros"] == 0
    assert vazio["cobertura_coleta"]["lacunas"]                             # a falta de coleta fica registrada
    falso.chamadas.clear()
    assert arquivar_pendentes(DEPOIS_DA_INTERRUPCAO + timedelta(minutes=1), s3=s3,
                              relogio=relogio(DEPOIS_DA_INTERRUPCAO)) == []
    assert falso.chamadas == []                                             # nada pendente: sem S3


def test_agendador_processa_um_dia_por_volta_e_conclui_a_varredura(app, pasta, falso, s3, monkeypatch):
    monkeypatch.setattr(arquivamento, "S3Client", type("F", (), {"da_configuracao": staticmethod(lambda c: s3)}))
    agora = sp(2026, 11, 27, 12)                      # pendentes: 26, 25, 24
    vistos = []
    for minuto in range(4):
        vistos += [r["data"] for r in arquivar_brutos_s3(agora + timedelta(minutes=minuto))]
    assert vistos == ["2026-11-26", "2026-11-25", "2026-11-24"]
    assert json.loads((pasta / "arquivamento-varredura.json").read_text())["ultima_varredura_completa"]


def test_dia_com_falha_nao_bloqueia_os_demais(app, pasta, falso, s3, monkeypatch):
    original = arquivamento.conferir_parquet

    def conferir(dia, *a, **k):
        resultado = original(dia, *a, **k)
        return {**resultado, "conteudo_confere": False} if dia == date(2026, 11, 26) else resultado
    monkeypatch.setattr(arquivamento, "conferir_parquet", conferir)
    # O dia mais recente falha sempre; com um dia por volta, o seguinte ainda é arquivado.
    with pytest.raises(ArquivamentoParcial) as erro:
        arquivar_pendentes(sp(2026, 11, 27, 12), s3=s3, relogio=relogio(sp(2026, 11, 27, 12)), max_dias=1)
    assert "2026-11-26" in str(erro.value)
    assert _manifestos(falso, date(2026, 11, 26)) == {}
    assert set(_manifestos(falso, date(2026, 11, 25))) and _manifestos(falso, DIA) == {}
    assert not (pasta / "arquivamento-varredura.json").exists()   # varredura não concluída


def test_lacuna_em_dia_antigo_e_detectada_na_varredura_completa(app, pasta, falso, s3):
    agora = DEPOIS_DA_INTERRUPCAO
    arquivar_pendentes(agora, s3=s3, relogio=relogio(agora))
    _lacuna("lacuna-tardia", sp(2026, 11, 24, 16, 0), sp(2026, 11, 24, 16, 30), "SPTransTimeoutError")
    db.session.commit()
    # Na janela de revisão (7 dias) o dia 24/11 não é revisto a cada volta...
    assert arquivar_pendentes(agora + timedelta(minutes=10), s3=s3, relogio=relogio(agora)) == []
    # ...mas a varredura completa (no máximo a cada hora) gera a revisão de metadados.
    revisados = arquivar_pendentes(agora + timedelta(minutes=61), s3=s3,
                                   relogio=relogio(agora + timedelta(minutes=61)))
    assert [r["data"] for r in revisados] == ["2026-11-24"]
    assert revisados[0]["motivo_revisao"] == "METADADOS_ALTERADOS"
    assert len(_manifestos(falso, DIA)) == 2


def test_parquet_local_removido_com_revisao_inalterada_nao_reexporta(app, pasta, falso, s3):
    arquivar_dia(DIA, s3=s3, relogio=relogio())
    (pasta / nome_arquivo(DIA)).unlink()
    assert DIA not in dias_pendentes(sp(2026, 11, 25, 12), diretorio=pasta)


# --- Cliente S3 com o modelo real do serviço (botocore Stubber) -------------------------

@pytest.fixture
def stub():
    import boto3
    from botocore.stub import Stubber
    cliente = boto3.session.Session().client(
        "s3", region_name="us-east-2", aws_access_key_id="teste", aws_secret_access_key="teste")
    with Stubber(cliente) as stubber:
        yield S3Client(BUCKET, cliente=cliente), stubber


def _head(dados):
    return {"ContentLength": len(dados), "ChecksumType": "FULL_OBJECT",
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(dados).digest()).decode()}


def test_stubber_parametros_validos_para_put_condicional_com_sha256(stub, tmp_path):
    from botocore.stub import ANY
    cliente, stubber = stub
    dados = b"conteudo-parquet"
    arquivo = tmp_path / "a.parquet"
    arquivo.write_bytes(dados)
    digest = hashlib.sha256(dados).hexdigest()
    stubber.add_response("put_object", {}, {
        "Bucket": BUCKET, "Key": "k", "Body": ANY, "ContentLength": len(dados),
        "ContentType": "application/vnd.apache.parquet", "IfNoneMatch": "*",
        "ChecksumSHA256": base64.b64encode(bytes.fromhex(digest)).decode(),
        "Metadata": {"sha256": digest}})
    stubber.add_response("head_object", _head(dados), {"Bucket": BUCKET, "Key": "k", "ChecksumMode": "ENABLED"})
    objeto = cliente.enviar_arquivo(arquivo, "k", sha256=digest, tamanho=len(dados),
                                    tipo_conteudo="application/vnd.apache.parquet")
    assert objeto.criado and objeto.sha256 == digest
    stubber.assert_no_pending_responses()


def test_stubber_412_com_mesmo_conteudo_e_idempotente(stub):
    cliente, stubber = stub
    dados = b"{}"
    stubber.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412)
    stubber.add_response("head_object", _head(dados))
    assert cliente.enviar_bytes(dados, "m.json", tipo_conteudo="application/json").criado is False


def test_stubber_412_com_outro_conteudo_e_divergente(stub):
    cliente, stubber = stub
    stubber.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412)
    stubber.add_response("head_object", _head(b"outro"))
    with pytest.raises(ObjetoDivergente):
        cliente.enviar_bytes(b"{}", "m.json", tipo_conteudo="application/json")


def test_stubber_bad_digest_e_falha_de_integridade(stub):
    cliente, stubber = stub
    stubber.add_client_error("put_object", service_error_code="BadDigest", http_status_code=400)
    with pytest.raises(IntegridadeRemotaFalhou):
        cliente.enviar_bytes(b"{}", "m.json", tipo_conteudo="application/json")


def test_stubber_head_404_e_ausente(stub):
    cliente, stubber = stub
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    assert cliente.consultar("inexistente") is None
