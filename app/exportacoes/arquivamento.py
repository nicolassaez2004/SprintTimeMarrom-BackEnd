"""Arquivamento no S3 dos brutos diários da US09 (cópia separada exigida pela US32).

Reaproveita, sem alterar, o mecanismo existente:

- ``parquet.arquivo_completo`` / ``_gravado_apos`` / ``_exportar`` (que usa
  ``gerar_parquet_diario`` e grava o recibo ``.publicacao.json`` da US09-T03);
- ``conferencia.conferir_parquet`` (todos os registros e campos contra o banco);
- ``qualidade.consolidar_qualidade`` (relatório diário da US13: início, fim e
  causa de cada lacuna, ciclos esperados/registrados e versão GTFS do dia).

Chaves endereçadas pelo conteúdo::

    {S3_PREFIXO}/brutos/registros_gps/ano=AAAA/mes=MM/dia=AAAA-MM-DD/sha256=<Parquet>/
        registros_gps_AAAA-MM-DD.parquet
        registros_gps_AAAA-MM-DD.publicacao.<sha16>.json    (recibo da publicação)
        conferencia-AAAA-MM-DD.<sha16>.json                 (US09-T03)
        qualidade-coleta-AAAA-MM-DD.<sha16>.json            (US13: lacunas do dia)
        manifesto-<revisao16>.json                          (gravado por último)

- **Revisão** = SHA-256 de (Parquet, recibo, relatório de lacunas sem o
  carimbo ``gerado_em``). Novo Parquet (dado atrasado) → outra pasta
  ``sha256=``; mesmo Parquet com recibo ou lacunas diferentes (ex.: lacuna
  fechada depois) → outro ``manifesto-<revisao>.json`` na mesma pasta, que
  reaproveita a conferência já feita sobre aqueles bytes. Nada é sobrescrito
  nem removido; a revisão vigente de um dia é o manifesto com maior
  ``arquivado_em`` em ``dia=AAAA-MM-DD/``.
- **Integridade antes do manifesto**: conteúdo, metadados, SHA-256 do arquivo e
  recibo ligado ao hash precisam conferir. O prazo das 06:00 não bloqueia: um
  dia publicado com atraso é arquivado com ``situacao = INTEGRO_FORA_DO_PRAZO``
  e ``prazo_atendido = false``.
- **Varredura**: todos os dias encerrados desde o primeiro ciclo de coleta,
  inclusive após interrupções maiores que os 7 dias de revisão da US09-T02.
Nada é apagado no MySQL nem no bucket.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from flask import current_app
from sqlalchemy import func, or_

from app import db
from app.core.lote import criar_app_lote
from app.core.tempo import FUSO
from app.exportacoes.conferencia import conferir_parquet
from app.exportacoes.parquet import (
    FONTE,
    FONTE_URL,
    LICENCA,
    LICENCA_URL,
    MARGEM_FECHAMENTO,
    MIME_PARQUET,
    REVISAO_DIAS,
    _ciclo_em_aberto,
    _exportar,
    _gravado_apos,
    arquivo_completo,
    dia_a_publicar,
    diretorio_exportacoes,
    nome_arquivo,
    periodo_utc,
    prazo_publicacao,
)
from app.integrations.s3 import ErroS3, ObjetoDivergente, S3Client
from app.models import ExecucaoColeta, LacunaColeta, VersaoGTFS
from app.operacao.arquivos import gravar_json
from app.storage import hash_arquivo

FORMATO_MANIFESTO = "time-marrom-brutos-s3-v2"
MIME_JSON = "application/json"
FONTE_COLETA = "OLHO_VIVO"
# Dias antigos (fora da janela de revisão) são revarridos no máximo a cada hora.
INTERVALO_VARREDURA_COMPLETA = timedelta(hours=1)
logger = logging.getLogger(__name__)


class ArquivamentoRecusado(RuntimeError):
    """O dia não pode ser arquivado agora (nenhum manifesto é publicado)."""


class ArquivamentoParcial(RuntimeError):
    """Alguns dias pendentes falharam; os demais foram processados."""


def _json(dados):
    def padrao(valor):
        if isinstance(valor, Decimal):
            return str(valor)  # sem perder precisão
        if isinstance(valor, (datetime, date)):
            return valor.isoformat()
        raise TypeError(type(valor).__name__)
    return (json.dumps(dados, ensure_ascii=False, indent=2, sort_keys=True, default=padrao)
            + "\n").encode("utf-8")


def _sha(dados):
    return hashlib.sha256(dados).hexdigest()


def prefixo_configurado(config):
    prefixo = (config.get("S3_PREFIXO") or "").strip().strip("/")
    if not prefixo or ".." in prefixo.split("/"):
        raise ArquivamentoRecusado("S3_PREFIXO inválido")
    return prefixo


def chave_dia(prefixo, dia):
    return f"{prefixo}/brutos/registros_gps/ano={dia:%Y}/mes={dia:%m}/dia={dia.isoformat()}"


def chave_base(prefixo, dia, digest):
    return f"{chave_dia(prefixo, dia)}/sha256={digest}"


def caminho_registro_local(diretorio, dia):
    return Path(diretorio) / f"arquivamento-{dia.isoformat()}.json"


def _ler_json_local(caminho):
    try:
        return json.loads(Path(caminho).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# --- Regras ---------------------------------------------------------------------

def situacao_conferencia(conferencia, digest):
    """``APROVADO``, ``INTEGRO_FORA_DO_PRAZO`` ou ``None`` (integridade divergente).

    Integridade: todos os registros e campos conferem, metadados (fonte,
    licença, período) conferem, o SHA-256 conferido é o do arquivo arquivado e
    o recibo da publicação está ligado a esse hash (``publicado_em``). Só o
    prazo pode faltar, e isso fica registrado — nunca é mascarado.
    """
    integro = (
        conferencia.get("conteudo_confere") is True
        and conferencia.get("metadados_conferem") is True
        and conferencia.get("sha256_arquivo") == digest
        and conferencia.get("registros_banco") == conferencia.get("registros_parquet")
        and conferencia.get("sha256_linhas_banco") == conferencia.get("sha256_linhas_parquet")
        and conferencia.get("publicado_em") is not None
    )
    if not integro:
        return None
    return "APROVADO" if conferencia.get("aprovado") is True else "INTEGRO_FORA_DO_PRAZO"


def impressao_qualidade(qualidade):
    """Conteúdo do relatório US13 sem o carimbo de geração (só muda com os dados)."""
    return _sha(_json({chave: valor for chave, valor in qualidade.items() if chave != "gerado_em"}))


def assinatura_cobertura(dia):
    """Detector barato de mudança nos insumos do relatório US13 do dia.

    Usa ``iniciada_em`` (indexado), com a folga de 1 h da US09, as lacunas que
    tocam o dia, os ciclos vizinhos que delimitam silêncios e as versões GTFS.
    Diferença aqui só provoca o recálculo do relatório; quem decide se há nova
    revisão é ``impressao_qualidade``.
    """
    inicio, fim = periodo_utc(dia)
    E, L, V = ExecucaoColeta, LacunaColeta, VersaoGTFS
    da_fonte = E.fonte == FONTE_COLETA
    janela = (da_fonte, E.iniciada_em >= inicio - timedelta(hours=1), E.iniciada_em < fim)
    ciclos = db.session.query(
        func.count(E.id), func.max(E.id), func.max(E.finalizada_em), func.max(E.confirmada_em),
    ).filter(*janela).one()
    estados = sorted(db.session.query(E.estado, func.count(E.id)).filter(*janela).group_by(E.estado).all())
    anterior = db.session.query(func.max(E.iniciada_em)).filter(da_fonte, E.iniciada_em < inicio).scalar()
    posterior = db.session.query(func.min(E.iniciada_em)).filter(da_fonte, E.iniciada_em >= fim).scalar()
    lacunas = (db.session.query(L.id, L.inicio, L.fim, L.causa)
               .filter(L.fonte == FONTE_COLETA, L.inicio < fim, or_(L.fim.is_(None), L.fim > inicio))
               .order_by(L.inicio, L.id).all())
    gtfs = db.session.query(func.count(V.id), func.max(V.capturada_em), func.max(V.vigencia_fim)).one()
    return _sha(_json({"ciclos": list(ciclos), "estados": [list(e) for e in estados],
                       "vizinhos": [anterior, posterior], "lacunas": [list(l) for l in lacunas],
                       "gtfs": list(gtfs)}))


def primeiro_dia_monitorado():
    primeiro = (db.session.query(func.min(ExecucaoColeta.iniciada_em))
                .filter(ExecucaoColeta.fonte == FONTE_COLETA).scalar())
    if primeiro is None:
        return None
    if primeiro.tzinfo is None:
        primeiro = primeiro.replace(tzinfo=timezone.utc)
    return primeiro.astimezone(FUSO).date()


# --- Preparação do Parquet (fluxo da US09) --------------------------------------

def _recibo_confere(caminho, dia, digest, registros):
    recibo = _ler_json_local(caminho.with_suffix(".publicacao.json"))
    return (recibo.get("sha256") == digest and recibo.get("data") == dia.isoformat()
            and recibo.get("registros") == registros)


def _preparar_parquet(diretorio, dia, relogio):
    """Garante o Parquet completo e atual do dia, com recibo, pelo fluxo da US09.

    Regera (``_exportar``) quando não há arquivo completo, quando um ciclo do dia
    foi gravado depois da exportação (dado atrasado) ou quando falta o recibo
    ligado ao SHA-256. Retorna (caminho, sha256, tamanho, motivo_da_regeração).
    """
    caminho = Path(diretorio) / nome_arquivo(dia)
    resumo = arquivo_completo(diretorio, dia)
    motivo = None
    if resumo is None:
        motivo = "ARQUIVAMENTO_SEM_ARQUIVO"
    elif _gravado_apos(dia, datetime.fromisoformat(resumo["gerado_em"])):
        motivo = "DADO_ATRASADO"
    else:
        digest, tamanho = hash_arquivo(caminho)
        if not _recibo_confere(caminho, dia, digest, resumo["registros"]):
            motivo = "ARQUIVAMENTO_SEM_RECIBO"
    if motivo:
        _exportar(Path(diretorio), dia, relogio, motivo)
        if arquivo_completo(diretorio, dia) is None:
            raise ArquivamentoRecusado("Parquet regerado não está completo")
        digest, tamanho = hash_arquivo(caminho)
    return caminho, digest, tamanho, motivo


# --- Manifestos ----------------------------------------------------------------

def _manifestos_da_pasta(s3, base, digest):
    """Manifestos v2 válidos já publicados para este Parquet, do mais recente ao mais antigo."""
    itens = []
    for chave in s3.listar(f"{base}/manifesto-"):
        if not chave.endswith(".json"):
            continue
        manifesto = s3.ler_json(chave)
        if manifesto.get("formato") == FORMATO_MANIFESTO and manifesto.get("parquet", {}).get("sha256") == digest:
            itens.append((manifesto.get("arquivado_em") or "", chave, manifesto))
    return [(chave, manifesto) for _, chave, manifesto in sorted(itens, reverse=True)]


def _registro(estado, dia, digest, chave_manifesto, s3, **extras):
    return {"estado": estado, "data": dia.isoformat(), "sha256": digest,
            "bucket": s3.bucket, "manifesto": chave_manifesto, **extras}


def arquivar_dia(dia, *, s3=None, prefixo=None, diretorio=None, relogio=None,
                 verificacao_completa=False):
    """Arquiva no S3 a revisão atual do dia ``dia`` (São Paulo).

    Idempotente: a mesma revisão (Parquet, recibo e relatório de lacunas) já
    publicada não é reenviada. Falhas deixam a revisão sem manifesto e são
    retomadas depois; objetos idênticos já enviados são reaproveitados.
    """
    if isinstance(dia, datetime) or not isinstance(dia, date):
        raise TypeError("dia deve ser datetime.date")
    config = current_app.config
    s3 = s3 or S3Client.da_configuracao(config)
    prefixo = prefixo or prefixo_configurado(config)
    relogio = relogio or (lambda: datetime.now(timezone.utc))
    diretorio = Path(diretorio or diretorio_exportacoes())
    inicio, fim = periodo_utc(dia)
    if relogio() < fim + MARGEM_FECHAMENTO:
        raise ArquivamentoRecusado(f"{dia}: dia ainda não encerrado")
    if _ciclo_em_aberto(dia):
        raise ArquivamentoRecusado(f"{dia}: há ciclo de coleta do dia em andamento")

    caminho, digest, tamanho, regerado = _preparar_parquet(diretorio, dia, relogio)
    parquet_gerado_em = arquivo_completo(diretorio, dia)["gerado_em"]
    base = chave_base(prefixo, dia, digest)
    chave_parquet = f"{base}/{nome_arquivo(dia)}"
    recibo_bytes = caminho.with_suffix(".publicacao.json").read_bytes()
    recibo = json.loads(recibo_bytes)
    if recibo.get("sha256") != digest:
        raise ArquivamentoRecusado(f"{dia}: recibo não corresponde ao Parquet")
    assinatura = assinatura_cobertura(dia)
    # US13: lacunas (registradas e silêncios inferidos) e ciclos do dia, sem alterá-los.
    from app.qualidade.service import consolidar_qualidade
    qualidade = consolidar_qualidade(dia, dia, agora=relogio())
    revisao = _sha(_json({"parquet": digest, "recibo": _sha(recibo_bytes),
                          "qualidade": impressao_qualidade(qualidade)}))
    chave_manifesto = f"{base}/manifesto-{revisao[:16]}.json"
    local = {"parquet_gerado_em": parquet_gerado_em, "recibo_sha256": recibo["sha256"],
             "assinatura_cobertura": assinatura, "revisao": revisao}

    if s3.consultar(chave_manifesto) is not None:
        existente = s3.ler_json(chave_manifesto)
        objeto = s3.consultar(chave_parquet)
        if existente.get("revisao") != revisao or objeto is None or objeto.sha256 != digest:
            raise ObjetoDivergente(f"{chave_manifesto}: manifesto existente não corresponde à revisão")
        registro = _registro("JA_ARQUIVADO", dia, digest, chave_manifesto, s3,
                             arquivado_em=existente.get("arquivado_em"), **local)
        gravar_json(caminho_registro_local(diretorio, dia), registro)
        return registro

    anteriores = _manifestos_da_pasta(s3, base, digest)
    metadados = {"data": dia.isoformat(), "licenca": LICENCA, "historia": "US09"}
    objetos = [("parquet", s3.enviar_arquivo(caminho, chave_parquet, sha256=digest, tamanho=tamanho,
                                             tipo_conteudo=MIME_PARQUET, metadados=metadados))]
    reaproveitavel = [
        (chave, m) for chave, m in anteriores
        if any(o.get("papel") == "recibo_publicacao" and o.get("sha256") == _sha(recibo_bytes)
               for o in m.get("objetos", []))
    ]
    if reaproveitavel:
        # Mesmo Parquet e mesmo recibo: a conferência de todos os registros/campos
        # já feita sobre estes bytes continua válida (brutos imutáveis, US12), assim
        # como o prazo apurado. Recibo diferente exige nova conferência do prazo.
        chave_anterior, anterior = reaproveitavel[0]
        conferencia_ref = dict(anterior["conferencia"])
        objeto_conf = s3.consultar(conferencia_ref["chave"])
        if objeto_conf is None or objeto_conf.sha256 != conferencia_ref["sha256"]:
            raise ObjetoDivergente(f"{conferencia_ref['chave']}: conferência anterior ausente ou divergente")
        conferencia_ref["reutilizada_de"] = chave_anterior
        objetos.append(("conferencia", objeto_conf))
    else:
        # US09-T03: todos os registros e campos do arquivo contra o banco (streaming).
        conferencia = conferir_parquet(dia, caminho, verificado_em=relogio())
        gravar_json(diretorio / f"conferencia-{dia.isoformat()}.json", conferencia)
        situacao = situacao_conferencia(conferencia, digest)
        if situacao is None:
            raise ArquivamentoRecusado(f"{dia}: integridade divergente na conferência; nenhum manifesto publicado")
        conferencia_bytes = _json(conferencia)
        objeto_conf = s3.enviar_bytes(
            conferencia_bytes, f"{base}/conferencia-{dia.isoformat()}.{_sha(conferencia_bytes)[:16]}.json",
            tipo_conteudo=MIME_JSON, metadados=metadados)
        objetos.append(("conferencia", objeto_conf))
        conferencia_ref = {
            **{chave: conferencia[chave] for chave in (
                "verificado_em", "conteudo_confere", "metadados_conferem", "registros_banco",
                "registros_parquet", "sha256_linhas_banco", "sha256_linhas_parquet",
                "publicado_em", "prazo_atendido", "aprovado")},
            "situacao": situacao, "chave": objeto_conf.chave, "sha256": objeto_conf.sha256,
            "reutilizada_de": None,
        }
    qualidade_bytes = _json(qualidade)
    objetos += [
        ("recibo_publicacao", s3.enviar_bytes(
            recibo_bytes, f"{base}/{nome_arquivo(dia).removesuffix('.parquet')}.publicacao."
                          f"{_sha(recibo_bytes)[:16]}.json", tipo_conteudo=MIME_JSON, metadados=metadados)),
        ("qualidade_coleta", s3.enviar_bytes(
            qualidade_bytes, f"{base}/qualidade-coleta-{dia.isoformat()}.{_sha(qualidade_bytes)[:16]}.json",
            tipo_conteudo=MIME_JSON, metadados=metadados)),
    ]
    releitura = s3.verificar_conteudo(chave_parquet, digest) if verificacao_completa else None

    dia_qualidade = qualidade["dias"][0]
    arquivado_em = relogio().astimezone(timezone.utc)
    manifesto = {
        "formato": FORMATO_MANIFESTO,
        "historias": ["US09", "US32", "US13"],
        "revisao": revisao,
        "revisao_anterior": anteriores[0][0] if anteriores else None,
        "motivo_revisao": "METADADOS_ALTERADOS" if anteriores else (regerado or "PARQUET_PUBLICADO"),
        "data": dia.isoformat(), "fuso": "America/Sao_Paulo",
        "periodo_utc": {"inicio": inicio.isoformat(), "fim_exclusivo": fim.isoformat()},
        "fonte": FONTE, "fonte_url": FONTE_URL, "licenca": LICENCA, "licenca_url": LICENCA_URL,
        "bucket": s3.bucket, "prefixo": prefixo, "arquivado_em": arquivado_em.isoformat(),
        "parquet": {"chave": chave_parquet, "sha256": digest, "tamanho_bytes": tamanho,
                    "registros": conferencia_ref["registros_parquet"], "gerado_em": parquet_gerado_em,
                    "regerado_para_arquivar": regerado},
        "publicacao": {"publicado_em": recibo.get("publicado_em"), "motivo": recibo.get("motivo"),
                       "prazo": prazo_publicacao(dia).isoformat(),
                       "prazo_atendido": conferencia_ref["prazo_atendido"]},
        "conferencia": conferencia_ref,
        "cobertura_coleta": {
            "relatorio": "US13 (app.qualidade.service.consolidar_qualidade)",
            "impressao": impressao_qualidade(qualidade),
            "resumo_dia": {k: v for k, v in dia_qualidade.items() if k not in ("lacunas", "gtfs", "data")},
            "gtfs": dia_qualidade["gtfs"],
            "lacunas": dia_qualidade["lacunas"],
            "observacao": "Lacunas são registradas e nunca preenchidas nos brutos (US29).",
        },
        "objetos": [{"papel": papel, "chave": o.chave, "sha256": o.sha256,
                     "tamanho_bytes": o.tamanho, "criado_nesta_execucao": o.criado}
                    for papel, o in objetos],
        "verificacao_remota": {"checksum_sha256_do_s3": True,
                               "releitura_completa": releitura is not None},
    }
    try:
        s3.enviar_bytes(_json(manifesto), chave_manifesto, tipo_conteudo=MIME_JSON, metadados=metadados)
    except ObjetoDivergente:
        # Outro processo publicou a mesma revisão entre a consulta e o envio.
        concorrente = s3.ler_json(chave_manifesto)
        if concorrente.get("revisao") != revisao:
            raise
        manifesto = concorrente
    registro = _registro("ARQUIVADO", dia, digest, chave_manifesto, s3,
                         arquivado_em=manifesto["arquivado_em"],
                         registros=conferencia_ref["registros_parquet"],
                         situacao=conferencia_ref["situacao"],
                         lacunas_no_dia=len(dia_qualidade["lacunas"]),
                         regerado=regerado, motivo_revisao=manifesto["motivo_revisao"], **local)
    gravar_json(caminho_registro_local(diretorio, dia), registro)
    logger.info(json.dumps({"evento": "brutos_s3_arquivado", **registro}, ensure_ascii=False))
    return registro


# --- Varredura (agendador e CLI) --------------------------------------------------

def _arquivado_localmente(diretorio, dia):
    """Sem chamar o S3: a revisão arquivada continua sendo a atual?

    Confere o registro local contra o recibo (regravado pela US09 a cada
    republicação), a data de geração do Parquet, dado atrasado e a assinatura
    da cobertura (lacunas/ciclos). Parquet local ausente com registro e
    assinatura iguais continua arquivado (nada a republicar).
    """
    registro = _ler_json_local(caminho_registro_local(diretorio, dia))
    if registro.get("estado") not in ("ARQUIVADO", "JA_ARQUIVADO") or not registro.get("revisao"):
        return False
    resumo = arquivo_completo(diretorio, dia)
    if resumo is not None:
        recibo = _ler_json_local(resumo["caminho"].with_suffix(".publicacao.json"))
        if (recibo.get("sha256") != registro.get("sha256")
                or resumo["gerado_em"] != registro.get("parquet_gerado_em")
                or _gravado_apos(dia, datetime.fromisoformat(resumo["gerado_em"]))):
            return False
    return assinatura_cobertura(dia) == registro.get("assinatura_cobertura")


def dias_pendentes(agora, *, diretorio=None, completa=True):
    """Dias encerrados ainda não arquivados (ou com revisão nova), do mais recente ao mais antigo.

    Vai do primeiro dia com ciclo de coleta até o último dia encerrado, sem o
    limite de 7 dias da US09-T02. Com ``completa=False``, só a janela de revisão.
    """
    diretorio = Path(diretorio or diretorio_exportacoes())
    primeiro, ultimo = primeiro_dia_monitorado(), dia_a_publicar(agora)
    if primeiro is None or ultimo < primeiro:
        return []
    if not completa:
        primeiro = max(primeiro, ultimo - timedelta(days=REVISAO_DIAS - 1))
    dias, dia = [], ultimo
    while dia >= primeiro:
        if not _arquivado_localmente(diretorio, dia):
            dias.append(dia)
        dia -= timedelta(days=1)
    return dias


def arquivar_pendentes(agora, *, s3=None, prefixo=None, diretorio=None, relogio=None,
                       max_dias=None, forcar_varredura_completa=False):
    """Arquiva os dias pendentes; uma falha não impede os demais dias.

    No agendador, a janela de revisão é verificada a cada volta e a varredura de
    todos os dias, no máximo a cada ``INTERVALO_VARREDURA_COMPLETA`` (e sempre na
    primeira volta após um reinício, pois o estado fica no diretório).
    ``max_dias`` limita quantos dias são processados por chamada.
    """
    diretorio = Path(diretorio or diretorio_exportacoes())
    estado_caminho = diretorio / "arquivamento-varredura.json"
    estado = _ler_json_local(estado_caminho)
    try:
        ultima = datetime.fromisoformat(estado["ultima_varredura_completa"])
    except (KeyError, TypeError, ValueError):
        ultima = None
    completa = forcar_varredura_completa or ultima is None or agora - ultima >= INTERVALO_VARREDURA_COMPLETA
    pendentes = dias_pendentes(agora, diretorio=diretorio, completa=completa)
    resultados, falhas = [], []
    for dia in pendentes:
        # O limite conta só sucessos: um dia que falha não impede os mais antigos.
        if max_dias and len(resultados) >= max_dias:
            break
        try:
            resultados.append(arquivar_dia(dia, s3=s3, prefixo=prefixo, diretorio=diretorio,
                                           relogio=relogio))
        except Exception as erro:
            db.session.rollback()
            falhas.append({"data": dia.isoformat(), "tipo_erro": type(erro).__name__})
            logger.error(json.dumps({"evento": "brutos_s3_falha", "data": dia.isoformat(),
                                     "tipo_erro": type(erro).__name__}))
    if completa and not falhas and len(resultados) == len(pendentes):
        gravar_json(estado_caminho, {"ultima_varredura_completa": agora.isoformat()})
    if falhas:
        raise ArquivamentoParcial(json.dumps(falhas))
    return resultados


def arquivar_brutos_s3(agora):
    """Tarefa periódica opcional de ``app.tarefas``: nada faz se desabilitada.

    Um dia pesado por volta, para não atrasar as demais tarefas periódicas.
    """
    if not current_app.config.get("S3_ARQUIVAMENTO_HABILITADO"):
        return None
    return arquivar_pendentes(agora, max_dias=1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Arquiva no S3 o Parquet diário dos brutos (US09/US32)")
    alvo = parser.add_mutually_exclusive_group(required=True)
    alvo.add_argument("--data", type=date.fromisoformat, help="dia em America/Sao_Paulo (AAAA-MM-DD)")
    alvo.add_argument("--pendentes", action="store_true",
                      help="todos os dias encerrados ainda não arquivados (ou com revisão nova)")
    parser.add_argument("--verificacao-completa", action="store_true",
                        help="relê o Parquet do S3 e confere o SHA-256 dos bytes")
    args = parser.parse_args(argv)
    app = criar_app_lote()
    with app.app_context():
        try:
            if args.pendentes:
                resultado = arquivar_pendentes(datetime.now(timezone.utc), forcar_varredura_completa=True)
            else:
                resultado = arquivar_dia(args.data, verificacao_completa=args.verificacao_completa)
            print(json.dumps(resultado, ensure_ascii=False))
            return 0
        except (ErroS3, ArquivamentoRecusado, ArquivamentoParcial) as erro:
            print(json.dumps({"estado": "FALHA", "tipo_erro": type(erro).__name__,
                              "mensagem": str(erro)}, ensure_ascii=False))
            return 1
        except Exception as erro:  # SQL/HTTP podem conter dados sensíveis: só o tipo
            print(json.dumps({"estado": "FALHA", "tipo_erro": type(erro).__name__}))
            return 1
        finally:
            db.session.remove()
            db.engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
