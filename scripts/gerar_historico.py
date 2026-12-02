"""US31-T02A/T02B: gerador de histórico SINTÉTICO em lotes, com semente fixa e relações válidas.

Gera, dia a dia, o que a coleta e o processamento gravariam (diagrama de classes, p. 2 a 4):

- ``ExecucaoColeta`` a cada ``intervalo_s``, com ``chave_logica`` determinística; ciclos dentro de
  uma ``LacunaColeta`` ficam FALHA, sem registros (a lacuna é o intervalo sem cobertura, nunca
  preenchida com posições inventadas);
- ``RegistroBrutoGPS`` apontando ao ciclo que o persistiu: cada veículo tem posição nova em
  ``fracao_novos`` dos ciclos (coleta real: novos ÷ recebidos ≈ 0,70);
- ``ObservacaoTratada`` para cada bruto (versão de correspondência e GTFS; ``fracao_invalidas``
  marcadas inválidas com motivo);
- ``IndicadorOperacional`` por janela de 15 min: CUMPRIMENTO e PONTUALIDADE por linha e sentido e,
  nas ``linhas_com_parada``, os indicadores por parada — a mesma mistura que a agenda publica e que
  /series, /indicadores e o cenário da US27 consultam. Cada indicador leva o bloco
  ``qualidade.falhas_coleta`` da sua janela, contado dos ciclos e lacunas gerados (US26);
- ``VerificacaoSaude`` (API e PAINEL a cada minuto), lida pelo painel de saúde (US30).

Memória limitada: um dia por transação, gravado em lotes de ``lote`` linhas. Cada dia é independente:
gerador aleatório próprio (semente + índice do dia) e ids em blocos fixos do dia, então o conteúdo de
um dia não depende da ordem nem de quantos processos geram (``processos``); ``retomar=True`` grava só
os dias ausentes, e a ``chave_logica`` única dos ciclos impede gravar um dia duas vezes. Distribuição por hora: perfil horário MEDIDO em maio/2026
(``docs/desempenho/US31-T01-volume.json``). Distribuição por linha, ``fracao_novos`` e lacunas são
hipóteses declaradas nos parâmetros. ``--estimar`` projeta contagens e tamanho sem gravar nada.

Proteção: só grava em SQLite (testes) ou em MySQL LOCAL, base ``us31_*``, com ``permitir=True``,
``US31_BASE_DESCARTAVEL`` igual ao nome da base e sem nenhum dado não sintético. A CLI também
recusa gerar se a estimativa não couber no disco do MySQL (manifesto AGUARDANDO_INFRAESTRUTURA).

Uso: ``python -m scripts.gerar_historico --dias 1 --veiculos 200 --linhas 20 --manifesto m.json``
(base em ``US31_HISTORICO_MYSQL_URL``), ou ``gerar(engine, Parametros(...), permitir=True)``.
"""
import argparse
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import time
import uuid

from sqlalchemy import insert, text

UTC = timezone.utc
NAMESPACE = uuid.UUID("3b0f6c4e-31a0-4d1e-9a35-000000000031")
VERSAO = "sintetico-us31-v1"
VERSAO_GERADOR = "gerar_historico-us31-t02b-3"
JANELA = timedelta(minutes=15)
FUSO_SP = timezone(timedelta(hours=-3))  # São Paulo sem horário de verão desde 2019
HOSTS_LOCAIS = ("127.0.0.1", "localhost", "::1")
TABELAS = ("execucoes_coleta", "lacunas_coleta", "registros_gps", "observacoes_tratadas",
           "indicadores_operacionais", "verificacoes_saude")
# Fração da frota ativa por hora de São Paulo: posições únicas por hora no mês real de maio/2026
# (Insper, 31 dias) divididas pela hora de pico (8h). Fonte: docs/desempenho/US31-T01-volume.json.
PERFIL_HORARIO_MAIO_2026 = (0.33, 0.154, 0.107, 0.132, 0.337, 0.636, 0.86, 0.971, 1.0, 0.977, 0.935, 0.906,
                            0.899, 0.878, 0.865, 0.879, 0.922, 0.957, 0.969, 0.957, 0.883, 0.791, 0.674, 0.588)
POR_LINHA = (("CUMPRIMENTO_VIAGENS", "%"), ("PONTUALIDADE_VIAGENS", "%"))
POR_PARADA = (("FREQUENCIA_OBSERVADA", "viagens/h"), ("FREQUENCIA_PROGRAMADA", "viagens/h"),
              ("REGULARIDADE_INTERVALOS", "cv"), ("ESPERA_ESTIMADA", "min"), ("EXCESSO_ESPERA", "min"))
# Bytes por linha (dados + índices) no MySQL. registros_gps: medido na base real (US31-T01).
# As demais: medidas no ensaio local da US31-T02B (MySQL 8.0.46, information_schema após ANALYZE,
# 2 dias, 885.717 brutos; tabelas pequenas superestimam pelo mínimo de páginas do InnoDB).
BYTES_POR_LINHA = {"registros_gps": 373.5, "observacoes_tratadas": 767.0, "indicadores_operacionais": 1400.0,
                   "execucoes_coleta": 373.0, "verificacoes_saude": 373.0}
BYTES_REGISTRO_GPS = BYTES_POR_LINHA["registros_gps"]
MARGEM_DISCO = 1.3  # redo/undo, tabelas temporárias e crescimento de páginas além dos dados medidos
# Escala calibrada pela US31-T01 (mês real de maio/2026): 14,29 milhões de posições únicas por dia,
# ≈ 2.600 linhas. Veículos de pico tais que ciclos/dia × veículos × perfil médio × 0,70 ≈ 14,29 mi.
POSICOES_POR_DIA_CALIBRADAS = 14_290_000
ESCALA_CALIBRADA = {"dias": 1826, "linhas": 2600,
                    "veiculos": round(POSICOES_POR_DIA_CALIBRADAS / (2880 * 0.70 * (sum(PERFIL_HORARIO_MAIO_2026) / 24)))}


@dataclass(frozen=True)
class Parametros:
    inicio: str = "2021-12-01T03:00:00+00:00"   # 00:00 em São Paulo
    dias: float = 1.0
    veiculos: int = 200                        # posições recebidas por ciclo na hora de pico
    linhas: int = 20
    intervalo_s: int = 30
    fracao_novos: float = 0.70                 # coleta real 26/11/2026: 7.483 novos ÷ 10.727 recebidos
    fracao_invalidas: float = 0.05
    lacunas_por_dia: int = 1
    duracao_lacuna_min: int = 10
    indicadores: bool = True
    linhas_com_parada: int = 4                 # como a massa da US27: 4 linhas com indicadores por parada
    paradas_por_linha: int = 3
    sondagens: bool = True                     # VerificacaoSaude de API e PAINEL a cada minuto (US30)
    semente: int = 31
    id_inicial_bruto: int = 1
    perfil_horario: tuple | None = PERFIL_HORARIO_MAIO_2026  # None = frota inteira o dia todo
    lote: int = 5000                           # linhas por INSERT; limita a memória do gerador


def _uid(*partes):
    return str(uuid.uuid5(NAMESPACE, ":".join(map(str, partes))))


def _naive(t):
    """Instante em UTC com fuso (o tipo ``UTCDateTime`` do modelo recusa horário sem fuso)."""
    return t.astimezone(UTC)


def linhas_sinteticas(n):
    return [f"8{n_:04d}-31" if n > 1000 else f"8{n_:03d}-31" for n_ in range(n)]


def paradas_sinteticas(linha, n):
    return [f"{linha.split('-')[0]}P{i}" for i in range(n)]


def _frota(p):
    """Veículos por linha com a forma medida na coleta real (mediana baixa, poucas linhas cheias)."""
    aleatorio = random.Random(p.semente)
    linhas = linhas_sinteticas(p.linhas)
    pesos = [1 / (1 + i) ** 0.6 for i in range(p.linhas)]
    return [(f"7{v:05d}", aleatorio.choices(linhas, pesos)[0]) for v in range(p.veiculos)]


def _aleatorio_do_dia(p, indice):
    """Um gerador por dia: retomar no dia N reproduz o mesmo conteúdo da execução contínua."""
    return random.Random(f"{p.semente}:dia:{indice}")


def _ciclos_do_dia(p, dia_inicio, dia_fim, aleatorio):
    """Lacunas do dia, sem sobreposição: uma que começaria dentro da anterior passa para o fim dela."""
    total = int((dia_fim - dia_inicio).total_seconds() // p.intervalo_s)
    inicios = sorted(dia_inicio + timedelta(seconds=aleatorio.randrange(0, max(total - 1, 1)) * p.intervalo_s)
                     for _ in range(p.lacunas_por_dia))
    lacunas, fim_anterior = [], None
    for inicio in inicios:
        inicio = max(inicio, fim_anterior) if fim_anterior else inicio
        if inicio >= dia_fim:
            break
        fim_anterior = inicio + timedelta(minutes=p.duracao_lacuna_min)
        lacunas.append((_uid(p.semente, "lacuna", inicio.isoformat()), inicio, fim_anterior))
    return total, lacunas


def ativos(p, instante):
    """Veículos que respondem no ciclo: a frota de pico × fração da hora de São Paulo."""
    if p.perfil_horario is None:
        return p.veiculos
    return round(p.veiculos * p.perfil_horario[instante.astimezone(FUSO_SP).hour])


def indicadores_por_janela(p):
    if not p.indicadores:
        return 0
    return 2 * (p.linhas * len(POR_LINHA) + min(p.linhas_com_parada, p.linhas) * p.paradas_por_linha * len(POR_PARADA))


def estimar(p=Parametros()):
    """Contagens e tamanho esperados, sem gravar: para decidir a escala antes de gerar."""
    inicio = datetime.fromisoformat(p.inicio).astimezone(UTC)
    ciclos = int(p.dias * 86400 // p.intervalo_s)
    perfil = p.perfil_horario or (1.0,) * 24
    passo = max(1, ciclos // 20000)
    amostra = range(0, ciclos, passo)
    fracao_media = (sum(perfil[(inicio + timedelta(seconds=k * p.intervalo_s)).astimezone(FUSO_SP).hour]
                        for k in amostra) / len(amostra)) if ciclos else 0
    ciclos_lacuna = int(p.dias * p.lacunas_por_dia * p.duracao_lacuna_min * 60 // p.intervalo_s)
    brutos = round((ciclos - ciclos_lacuna) * p.veiculos * fracao_media * p.fracao_novos)
    contagens = {"execucoes_coleta": ciclos, "registros_gps": brutos, "observacoes_tratadas": brutos,
                 "indicadores_operacionais": int(p.dias * 96) * indicadores_por_janela(p),
                 "verificacoes_saude": int(p.dias * 1440) * 2 if p.sondagens else 0}
    gb = {t: round(n * BYTES_POR_LINHA[t] / 2**30, 2) for t, n in contagens.items()}
    return {"aproximado": True, "ciclos": ciclos, "ciclos_em_lacuna": ciclos_lacuna, **contagens,
            "registros_gps_gb": gb["registros_gps"], "gb_por_tabela": gb, "gb_total": round(sum(gb.values()), 2),
            "gb_com_margem": round(sum(gb.values()) * MARGEM_DISCO, 2),
            "origem_tamanho": f"bytes/linha {BYTES_POR_LINHA} (registros_gps medido na base real, US31-T01; "
                              f"demais no ensaio local da T02B); margem {MARGEM_DISCO}× para redo/temporários"}


# --- Proteção da base -----------------------------------------------------------------------

def exigir_base_descartavel(engine, permitir):
    """Recusa qualquer base que não seja comprovadamente descartável e isolada."""
    from sqlalchemy import inspect

    if engine.dialect.name in ("mysql", "mariadb"):
        url = engine.url
        if not permitir or url.host not in HOSTS_LOCAIS:
            raise ValueError("gerador só grava em MySQL local isolado, com permitir=True")
        if not (url.database or "").startswith("us31_"):
            raise ValueError("a base sintética deve se chamar us31_*")
        if os.getenv("US31_BASE_DESCARTAVEL") != url.database:
            raise ValueError(f"confirme a base descartável com US31_BASE_DESCARTAVEL={url.database}")
    elif engine.dialect.name != "sqlite":
        raise ValueError("gerador só grava em SQLite (testes) ou MySQL local")
    existentes = set(inspect(engine).get_table_names())
    with engine.connect() as c:
        verificacoes = {
            "linhas": "SELECT COUNT(*) FROM linhas WHERE nome NOT LIKE 'Linha sint%'",
            "observacoes_tratadas": f"SELECT COUNT(*) FROM observacoes_tratadas WHERE versao_correspondencia <> '{VERSAO}'",
            "indicadores_operacionais": "SELECT COUNT(*) FROM indicadores_operacionais "
                                        f"WHERE versao_conjunto <> 'historico-{VERSAO}'",
        }
        for tabela, sql in verificacoes.items():
            if tabela in existentes and c.execute(text(sql)).scalar():
                raise ValueError(f"a base tem dados não sintéticos em {tabela}: recusada")


def _disco_livre_gb(engine):
    """Espaço livre no diretório de dados do MySQL local (None se não for acessível daqui)."""
    with engine.connect() as c:
        pasta = c.execute(text("SELECT @@datadir")).scalar()
    return round(shutil.disk_usage(pasta).free / 2**30, 1) if pasta and Path(pasta).exists() else None


def capacidade(estimativa, livre_gb, max_gb=None):
    """(recursos, motivo de recusa ou None): a massa com margem precisa caber no disco e no limite."""
    limites = [x for x in (livre_gb, max_gb) if x is not None]
    limite = min(limites) if limites else None
    recursos = {"disco_livre_gb": livre_gb, "max_gb": max_gb, "limite_gb": limite,
                "necessario_gb_com_margem": estimativa["gb_com_margem"]}
    if limite is None:
        return recursos, "espaço livre do MySQL desconhecido e sem --max-gb: geração recusada"
    if estimativa["gb_com_margem"] > limite:
        return recursos, (f"a estimativa ({estimativa['gb_com_margem']} GB com margem) não cabe no limite "
                          f"({limite} GB)")
    return recursos, None


# --- Geração --------------------------------------------------------------------------------

def ciclos_por_dia(p):
    return 86400 // p.intervalo_s


def _ids_do_dia(p, indice):
    """Primeiro id de ciclo e de bruto do dia: blocos fixos por dia (capacidade máxima do dia), então
    cada dia é independente — pode ser gerado em qualquer ordem, em paralelo ou retomado, sempre com
    os mesmos ids. Os blocos deixam intervalos livres entre os dias (como lacunas de auto-incremento)."""
    return 1 + indice * ciclos_por_dia(p), p.id_inicial_bruto + indice * ciclos_por_dia(p) * p.veiculos


def _dias_feitos(c, p, inicio, fim):
    """Índices dos dias já gravados (cada dia é atômico); confere a semente pela chave do ciclo."""
    from sqlalchemy import func, select

    from app.models import ExecucaoColeta

    e = ExecucaoColeta.__table__.c
    primeiros = c.execute(select(e.id, e.prevista_em, e.chave_logica).where(
        e.prevista_em >= inicio, e.prevista_em < fim, (e.id - 1) % ciclos_por_dia(p) == 0)).all()
    feitos = set()
    for id_, prevista, chave in primeiros:
        prevista = datetime.fromisoformat(prevista) if isinstance(prevista, str) else prevista
        prevista = prevista.astimezone(UTC) if prevista.tzinfo else prevista.replace(tzinfo=UTC)
        if chave != _uid(p.semente, "ciclo", prevista.isoformat()):
            raise ValueError("a base tem ciclos de outro lote (semente ou parâmetros diferentes): recusada")
        feitos.add((id_ - 1) // ciclos_por_dia(p))
    if not feitos and c.execute(select(func.count()).select_from(ExecucaoColeta.__table__)).scalar():
        raise ValueError("a base tem ciclos de outro lote (semente ou parâmetros diferentes): recusada")
    return feitos


def _bloco_qualidade(a, b, p, gaps):
    """``qualidade.falhas_coleta`` da janela, no formato publicado pela US26 (regra do serviço)."""
    from app.qualidade.service import classificar_falhas

    esperados = int((b - a).total_seconds() // p.intervalo_s)
    afetadas = [g for g in gaps if g["inicio"] < b and a < g["fim"]]
    falhas = sum(1 for k in range(esperados)
                 if any(g["inicio"] <= a + timedelta(seconds=k * p.intervalo_s) < g["fim"] for g in afetadas))
    situacao, motivo = classificar_falhas(falhas, esperados, esperados - falhas, "SEM_CICLOS_ESPERADOS")
    return {"versao_regra": "falhas-coleta-1", "escopo": "COLETA_GLOBAL", "fonte": "OLHO_VIVO",
            "inicio": a.isoformat(), "fim": b.isoformat(), "intervalo_coleta_segundos": p.intervalo_s,
            "janelas_15min": 1, "janelas_sem_expectativa": 0, "ciclos_esperados": esperados,
            "ciclos_registrados": esperados, "ciclos_com_dados": esperados - falhas, "ciclos_falha": falhas,
            "ciclos_em_andamento": 0, "falhas_da_fonte": falhas, "sem_registro": 0, "falhas": falhas,
            "denominador": esperados, "percentual_falhas": round(100 * falhas / esperados, 2) if esperados else None,
            "situacao": situacao, "motivo": motivo,
            "lacunas": [{"id": g["id"], "inicio": g["inicio"].isoformat(), "fim": g["fim"].isoformat(),
                         "causa": g["causa"]} for g in afetadas]}


def _gerar_dia(engine, p, indice):
    """Grava o dia ``indice`` numa transação (o dia interrompido não fica pela metade) e devolve as
    contagens gravadas. Só depende de ``p`` e ``indice``: mesmo conteúdo em qualquer execução."""
    from app.models import (
        ExecucaoColeta, IndicadorOperacional, LacunaColeta, ObservacaoTratada, RegistroBrutoGPS, VerificacaoSaude,
    )

    inicio = datetime.fromisoformat(p.inicio).astimezone(UTC)
    dia = inicio + timedelta(days=indice)
    fim_dia = min(dia + timedelta(days=1), inicio + timedelta(days=p.dias))
    gtfs_id, frota = _uid(p.semente, "gtfs"), _frota(p)
    linhas = linhas_sinteticas(p.linhas)
    com_parada = linhas[:p.linhas_com_parada]
    aleatorio = _aleatorio_do_dia(p, indice)
    _, lacunas = _ciclos_do_dia(p, dia, fim_dia, aleatorio)
    gaps = [{"id": lacuna_id, "inicio": _naive(a), "fim": _naive(min(b, fim_dia)),
             "causa": "SPTRANS_HTTP_503", "fonte": "OLHO_VIVO"} for lacuna_id, a, b in lacunas if a < fim_dia]
    proximo_ciclo, proximo_bruto = _ids_do_dia(p, indice)
    modelos = {"execucoes_coleta": ExecucaoColeta, "registros_gps": RegistroBrutoGPS,
               "observacoes_tratadas": ObservacaoTratada, "indicadores_operacionais": IndicadorOperacional,
               "verificacoes_saude": VerificacaoSaude}
    pendentes = {t: [] for t in modelos}
    contagens = dict.fromkeys(TABELAS, 0)

    def gravar(c, forcar=False):
        # Quando uma lista enche, grava todas na ordem das chaves estrangeiras (ciclos → brutos →
        # tratadas): nenhuma tratada chega antes do seu bruto e a memória fica limitada ao lote.
        if not forcar and all(len(v) < p.lote for v in pendentes.values()):
            return
        for tabela, linhas_ in pendentes.items():
            if linhas_:
                c.execute(insert(modelos[tabela].__table__), linhas_)
                contagens[tabela] += len(linhas_)
                linhas_.clear()

    with engine.begin() as c:
        if gaps:
            c.execute(insert(LacunaColeta.__table__), gaps)
            contagens["lacunas_coleta"] += len(gaps)
        t = dia
        while t < fim_dia:
            em_lacuna = next((g["id"] for g in gaps if g["inicio"] <= _naive(t) < g["fim"]), None)
            novos = 0
            n_ativos = 0 if em_lacuna else ativos(p, t)
            for prefixo, linha in frota[:n_ativos]:
                if aleatorio.random() >= p.fracao_novos:
                    continue  # mesma posição do ciclo anterior: não é gravada de novo
                horario = t - timedelta(seconds=aleatorio.randint(1, 25))
                lat, lon = -23.55 + aleatorio.uniform(-0.2, 0.2), -46.63 + aleatorio.uniform(-0.2, 0.2)
                sentido = aleatorio.choice(("1", "2"))
                pendentes["registros_gps"].append({
                    "id": proximo_bruto, "execucao_id": proximo_ciclo, "veiculo_prefixo": prefixo,
                    "prefixo_origem": prefixo, "linha_origem": linha.split("-")[0], "sentido_origem": sentido,
                    "latitude": lat, "longitude": lon, "horario_gps": _naive(horario), "coletado_em": _naive(t),
                    "payload": {"p": prefixo, "a": True, "ta": horario.isoformat(), "py": lat, "px": lon,
                                "sintetico": "US31"}})
                invalida = aleatorio.random() < p.fracao_invalidas
                pendentes["observacoes_tratadas"].append({
                    "id": _uid(p.semente, "tratada", proximo_bruto), "bruto_id": proximo_bruto,
                    "valida": not invalida, "motivo_invalidez": "FORA_DO_TRACADO" if invalida else None,
                    "versao_correspondencia": VERSAO, "versao_gtfs_id": gtfs_id, "linha_codigo": linha,
                    "sentido_gtfs": "0" if sentido == "1" else "1", "versao_validacao": VERSAO,
                    "processada_em": _naive(t + timedelta(seconds=40))})
                proximo_bruto += 1
                novos += 1
            pendentes["execucoes_coleta"].append({
                "id": proximo_ciclo, "fonte": "OLHO_VIVO", "prevista_em": _naive(t), "iniciada_em": _naive(t),
                "finalizada_em": _naive(t + timedelta(seconds=3)), "estado": "FALHA" if em_lacuna else "OK",
                "tentativas": 6 if em_lacuna else 1, "recebidos": 0 if em_lacuna else n_ativos,
                "novos_persistidos": novos, "erro": "SPTRANS_HTTP_503" if em_lacuna else None,
                "lacuna_id": em_lacuna, "chave_logica": _uid(p.semente, "ciclo", _naive(t).isoformat()),
                "confirmada_em": None if em_lacuna else _naive(t + timedelta(seconds=3)),
                "duracao_gravacao_ms": None if em_lacuna else 3000})
            proximo_ciclo += 1
            gravar(c)
            t += timedelta(seconds=p.intervalo_s)
        if p.sondagens:
            for minuto in range(int((fim_dia - dia).total_seconds() // 60)):
                instante_ = dia + timedelta(minutes=minuto, seconds=5)
                for componente in ("API", "PAINEL"):
                    falha = aleatorio.random() < 0.002
                    pendentes["verificacoes_saude"].append({
                        "id": _uid(p.semente, "saude", componente, instante_.isoformat()), "componente": componente,
                        "verificada_em": _naive(instante_), "estado": "INDISPONIVEL" if falha else "OK",
                        "latencia_ms": aleatorio.randint(40, 400), "status_http": 503 if falha else 200,
                        "detalhe": "HTTP_ERRO" if falha else "OK", "alvo": "sintetico-us31"})
            gravar(c)
        if p.indicadores:
            w = dia
            while w < fim_dia:
                qualidade = {"origem": "SINTETICA_US31", "falhas_coleta": _bloco_qualidade(w, w + JANELA, p, gaps)}
                for linha in linhas:
                    alvos = [(None, POR_LINHA)]
                    if linha in com_parada:
                        alvos += [(pc, POR_PARADA) for pc in paradas_sinteticas(linha, p.paradas_por_linha)]
                    for sentido in ("0", "1"):
                        for parada, tipos in alvos:
                            for tipo, unidade in tipos:
                                den = aleatorio.randint(1, 8) if unidade == "%" else None
                                num = aleatorio.randint(0, den) if den else None
                                chave = f"{p.semente}{linha}{sentido}{parada}{tipo}{w}"
                                pendentes["indicadores_operacionais"].append({
                                    "id": _uid(p.semente, "ind", linha, sentido, parada, tipo, w.isoformat()),
                                    "chave_resultado": hashlib.sha256(chave.encode()).hexdigest()[:64],
                                    "versao_gtfs_id": gtfs_id, "linha_codigo": linha, "sentido": sentido,
                                    "parada_codigo": parada, "indicador": tipo,
                                    "valor": 100.0 * num / den if den else round(aleatorio.uniform(0.5, 12), 3),
                                    "unidade": unidade, "periodo_inicio": _naive(w), "periodo_fim": _naive(w + JANELA),
                                    "contagem_numerador": num, "contagem_denominador": den,
                                    "versao_conjunto": f"historico-{VERSAO}", "versao_correspondencia": VERSAO,
                                    "versao_calculo": f"{tipo.lower()}-{VERSAO}", "qualidade": qualidade,
                                    "publicado_em": _naive(w + JANELA + timedelta(minutes=1))})
                    gravar(c)
                w += JANELA
        gravar(c, forcar=True)
    return contagens


_ENGINE_DO_PROCESSO = None


def _trabalhador(url, parametros, indice):
    """Um dia num processo filho (engine próprio por processo, reaproveitado entre dias)."""
    global _ENGINE_DO_PROCESSO
    from sqlalchemy import create_engine

    if _ENGINE_DO_PROCESSO is None:
        _ENGINE_DO_PROCESSO = create_engine(url, pool_size=1, connect_args={"read_timeout": 7200,
                                                                              "write_timeout": 7200})
    parametros["perfil_horario"] = tuple(parametros["perfil_horario"]) if parametros["perfil_horario"] else None
    return indice, _gerar_dia(_ENGINE_DO_PROCESSO, Parametros(**parametros), indice)


def gerar(engine, p=Parametros(), *, permitir=False, ao_dia=None, retomar=False, processos=1):
    """Grava o lote em ``engine`` e devolve o manifesto (parâmetros, contagens e intervalo).

    ``retomar=True`` grava só os dias ausentes de um lote interrompido, sem duplicar.
    ``processos`` > 1 grava dias em paralelo (MySQL): o conteúdo é o mesmo de ``processos=1``."""
    exigir_base_descartavel(engine, permitir)
    from app.models import ArquivoArmazenado, Linha, Parada, Veiculo, VersaoGTFS

    inicio = datetime.fromisoformat(p.inicio).astimezone(UTC)
    fim = inicio + timedelta(days=p.dias)
    total_dias = math.ceil(p.dias)
    gtfs_id, arquivo_id = _uid(p.semente, "gtfs"), _uid(p.semente, "arquivo")
    t0 = time.perf_counter()
    with engine.connect() as c:
        feitos = _dias_feitos(c, p, inicio, fim)
        com_setup = c.execute(text("SELECT COUNT(*) FROM versoes_gtfs WHERE id = :g"), {"g": gtfs_id}).scalar()
    if (feitos or com_setup) and not retomar:
        raise ValueError("a base já tem dias deste lote: use retomar=True (--retomar)")
    if not com_setup:
        frota, linhas = _frota(p), linhas_sinteticas(p.linhas)
        with engine.begin() as c:
            c.execute(insert(ArquivoArmazenado.__table__), [{
                "id": arquivo_id, "chave": f"gtfs/historico-us31-{p.semente}.zip",
                "nome_original": "historico-us31.zip", "mime_type": "application/zip", "tamanho_bytes": 0,
                "sha256": hashlib.sha256(gtfs_id.encode()).hexdigest(), "criado_em": _naive(inicio)}])
            c.execute(insert(VersaoGTFS.__table__), [{
                "id": gtfs_id, "capturada_em": _naive(inicio), "hash": hashlib.sha256(arquivo_id.encode()).hexdigest(),
                "vigencia_inicio": _naive(inicio).date(), "vigencia_fim": _naive(fim).date(), "arquivo_id": arquivo_id}])
            c.execute(insert(Linha.__table__), [{"versao_gtfs_id": gtfs_id, "codigo": l, "nome": f"Linha sintética {l}"}
                                                for l in linhas])
            if p.linhas_com_parada:
                c.execute(insert(Parada.__table__), [
                    {"versao_gtfs_id": gtfs_id, "codigo": pc, "nome": f"Parada sintética {pc}",
                     "latitude": -23.5 - i * 0.001, "longitude": -46.6 - i * 0.001}
                    for i, pc in enumerate(pc for l in linhas[:p.linhas_com_parada]
                                           for pc in paradas_sinteticas(l, p.paradas_por_linha))])
            for i in range(0, len(frota), p.lote):
                c.execute(insert(Veiculo.__table__), [{"prefixo": v} for v, _ in frota[i:i + p.lote]])
    pendentes = [i for i in range(total_dias) if i not in feitos]
    concluidos = len(feitos)

    def registrar(indice, contagens_dia):
        nonlocal concluidos
        concluidos += 1
        if ao_dia:
            ao_dia(inicio + timedelta(days=indice), {"dias_concluidos": concluidos, "dias_total": total_dias,
                                                     **contagens_dia})

    if processos > 1 and pendentes:
        import multiprocessing

        url = engine.url.render_as_string(hide_password=False)
        with multiprocessing.get_context("spawn").Pool(processos) as pool:
            for indice, contagens_dia in pool.imap_unordered(
                    _trabalho_args, [(url, asdict(p), i) for i in pendentes]):
                registrar(indice, contagens_dia)
    else:
        for indice in pendentes:
            registrar(indice, _gerar_dia(engine, p, indice))
    with engine.connect() as c:
        contagens = {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
                     for t in (*TABELAS, "versoes_gtfs", "linhas", "veiculos", "paradas")}
        ids = list(c.execute(text("SELECT MIN(id), MAX(id) FROM registros_gps")).one())
    parametros = asdict(p)
    segundos = time.perf_counter() - t0
    return {"gerador": "scripts/gerar_historico.py", "versao": VERSAO, "versao_gerador": VERSAO_GERADOR,
            "sintetico": True, "parametros": parametros,
            "hash_parametros": hashlib.sha256(json.dumps(parametros, sort_keys=True).encode()).hexdigest(),
            "intervalo_utc": [inicio.isoformat(), fim.isoformat()], "contagens": contagens,
            "dias_ja_presentes": len(feitos), "dias_gerados_nesta_execucao": len(pendentes), "processos": processos,
            "ids_brutos": ids, "segundos": round(segundos, 1),
            "registros_por_segundo": round(contagens["registros_gps"] / max(segundos, 1e-9))}


def _trabalho_args(args):
    return _trabalhador(*args)


def resumo_parcial(engine, p):
    """Lote interrompido: o prefixo contíguo de dias completos vira o intervalo conferível.
    Dias gravados depois de um buraco ficam fora do intervalo e são informados."""
    inicio = datetime.fromisoformat(p.inicio).astimezone(UTC)
    with engine.connect() as c:
        feitos = _dias_feitos(c, p, inicio, inicio + timedelta(days=p.dias))
        prefixo = 0
        while prefixo in feitos:
            prefixo += 1
        contagens = {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
                     for t in (*TABELAS, "versoes_gtfs", "linhas", "veiculos", "paradas")}
        ids = list(c.execute(text("SELECT MIN(id), MAX(id) FROM registros_gps")).one())
    fim = inicio + timedelta(days=prefixo)
    return {"estado": "INTERROMPIDO", "dias_total": math.ceil(p.dias), "dias_concluidos": len(feitos),
            "dias_contiguos": prefixo, "dias_fora_do_prefixo": sorted(feitos - set(range(prefixo))),
            "intervalo_utc": [inicio.isoformat(), fim.isoformat()], "contagens": contagens, "ids_brutos": ids,
            "parametros": asdict(p), "versao": VERSAO, "versao_gerador": VERSAO_GERADOR, "sintetico": True,
            "hash_parametros": hashlib.sha256(json.dumps(asdict(p), sort_keys=True).encode()).hexdigest()}


def conferir(engine, manifesto):
    """US31-T02B: confere a base contra o manifesto — intervalo, contagens, relações e marcação de
    dado sintético. Cada item traz o esperado, o encontrado e ``ok``; só leitura."""
    # Comparação em UTC sem fuso: o MySQL devolve DATETIME sem fuso e o SQLite, texto.
    inicio, fim = (datetime.fromisoformat(t).astimezone(UTC).replace(tzinfo=None) for t in manifesto["intervalo_utc"])
    itens = {}

    def item(nome, esperado, encontrado):
        itens[nome] = {"esperado": esperado, "encontrado": encontrado, "ok": esperado == encontrado}

    with engine.connect() as c:
        um = lambda sql: c.execute(text(sql)).scalar()  # noqa: E731
        for tabela, n in manifesto["contagens"].items():
            item(f"contagem.{tabela}", n, um(f"SELECT COUNT(*) FROM {tabela}"))

        def dt(v):
            v = datetime.fromisoformat(v) if isinstance(v, str) else v
            return v.astimezone(UTC).replace(tzinfo=None) if v is not None and v.tzinfo else v

        de, ate = map(dt, c.execute(text("SELECT MIN(prevista_em), MAX(prevista_em) FROM execucoes_coleta")).one())
        item("intervalo.ciclos_dentro_do_manifesto", True, bool(de and ate and inicio <= de and ate < fim))
        p = manifesto["parametros"]
        item("intervalo.primeiro_e_ultimo_ciclo", [str(inicio), str(fim - timedelta(seconds=p["intervalo_s"]))],
             [str(de), str(ate)])
        de, ate = map(dt, c.execute(text("SELECT MIN(periodo_inicio), MAX(periodo_fim) FROM indicadores_operacionais")).one())
        if p.get("indicadores", True):
            item("intervalo.indicadores_cobrem_o_manifesto", [str(inicio), str(fim)], [str(de), str(ate)])
        item("relacao.bruto_sem_ciclo", 0, um("SELECT COUNT(*) FROM registros_gps r LEFT JOIN execucoes_coleta e "
                                               "ON e.id = r.execucao_id WHERE e.id IS NULL"))
        item("relacao.bruto_em_ciclo_de_lacuna", 0, um("SELECT COUNT(*) FROM registros_gps r JOIN execucoes_coleta e "
                                                        "ON e.id = r.execucao_id WHERE e.lacuna_id IS NOT NULL"))
        item("relacao.tratada_sem_bruto", 0, um("SELECT COUNT(*) FROM observacoes_tratadas o LEFT JOIN registros_gps r "
                                                 "ON r.id = o.bruto_id WHERE r.id IS NULL"))
        item("relacao.bruto_sem_tratada", 0, um("SELECT COUNT(*) FROM registros_gps r LEFT JOIN observacoes_tratadas o "
                                                 "ON o.bruto_id = r.id WHERE o.id IS NULL"))
        item("relacao.indicador_de_linha_inexistente", 0, um(
            "SELECT COUNT(*) FROM indicadores_operacionais i LEFT JOIN linhas l ON l.codigo = i.linha_codigo "
            "AND l.versao_gtfs_id = i.versao_gtfs_id WHERE l.codigo IS NULL"))
        item("relacao.indicador_de_parada_inexistente", 0, um(
            "SELECT COUNT(*) FROM indicadores_operacionais i LEFT JOIN paradas s ON s.codigo = i.parada_codigo "
            "AND s.versao_gtfs_id = i.versao_gtfs_id WHERE i.parada_codigo IS NOT NULL AND s.codigo IS NULL"))
        item("sintetico.tratadas_fora_da_versao", 0, um(
            f"SELECT COUNT(*) FROM observacoes_tratadas WHERE versao_correspondencia <> '{VERSAO}'"))
        item("sintetico.indicadores_fora_do_conjunto", 0, um(
            f"SELECT COUNT(*) FROM indicadores_operacionais WHERE versao_conjunto <> 'historico-{VERSAO}'"))
        item("sintetico.linhas_sem_marca", 0, um("SELECT COUNT(*) FROM linhas WHERE nome NOT LIKE 'Linha sint%'"))
        item("sintetico.sondagens_sem_marca", 0, um(
            "SELECT COUNT(*) FROM verificacoes_saude WHERE alvo <> 'sintetico-us31'"))
        item("sintetico.ciclos_sem_chave_logica", 0, um("SELECT COUNT(*) FROM execucoes_coleta WHERE chave_logica IS NULL"))
        item("versoes.gtfs_unica", 1, um("SELECT COUNT(*) FROM versoes_gtfs"))
        item("versoes.tratadas_sem_versao_gtfs", 0, um(
            "SELECT COUNT(*) FROM observacoes_tratadas WHERE versao_gtfs_id IS NULL"))
        item("ids_brutos", manifesto["ids_brutos"], list(c.execute(text("SELECT MIN(id), MAX(id) FROM registros_gps")).one()))
        item("unicidade.prefixo_horario_repetido", 0, um(
            "SELECT COUNT(*) FROM (SELECT prefixo_origem, horario_gps FROM registros_gps "
            "GROUP BY prefixo_origem, horario_gps HAVING COUNT(*) > 1) d"))
        item("relacao.lacunas_sobrepostas", 0, um(
            "SELECT COUNT(*) FROM lacunas_coleta a JOIN lacunas_coleta b ON a.id < b.id "
            "AND a.inicio < b.fim AND b.inicio < a.fim"))
        item("relacao.ciclo_falha_sem_lacuna", 0, um(
            "SELECT COUNT(*) FROM execucoes_coleta WHERE estado <> 'OK' AND lacuna_id IS NULL"))
        item("contagem.novos_persistidos_igual_brutos", um("SELECT COUNT(*) FROM registros_gps"),
             int(um("SELECT COALESCE(SUM(novos_persistidos), 0) FROM execucoes_coleta")))  # MySQL: Decimal
        if c.dialect.name in ("mysql", "mariadb"):
            item("restricoes.foreign_key_checks", 1, um("SELECT @@foreign_key_checks"))
            item("restricoes.unique_prefixo_horario", 1, um(
                "SELECT COUNT(DISTINCT index_name) FROM information_schema.statistics WHERE table_schema = DATABASE() "
                "AND table_name = 'registros_gps' AND non_unique = 0 AND column_name = 'horario_gps'"))
    return {"ok": all(i["ok"] for i in itens.values()), "itens": itens}


def impressao_digital(engine):
    """SHA-256 de todas as linhas geradas em ordem de id: igual em duas bases = lote reproduzido.
    (Sem ``*_em`` de servidor: só os valores gravados pelo gerador.)"""
    colunas = {"execucoes_coleta": "id, prevista_em, estado, recebidos, novos_persistidos, lacuna_id",
               "lacunas_coleta": "id, inicio, fim, causa",
               "registros_gps": "id, execucao_id, prefixo_origem, linha_origem, horario_gps, latitude, longitude",
               "observacoes_tratadas": "id, bruto_id, valida, linha_codigo",
               "indicadores_operacionais": "id, linha_codigo, sentido, parada_codigo, indicador, valor, periodo_inicio",
               "verificacoes_saude": "id, componente, verificada_em, estado"}
    digest = hashlib.sha256()
    with engine.connect() as c:
        for tabela, campos in colunas.items():
            for linha in c.execution_options(yield_per=10000).execute(
                    text(f"SELECT {campos} FROM {tabela} ORDER BY id")):
                digest.update("|".join("" if v is None else str(v.replace(tzinfo=None) if isinstance(v, datetime)
                                                                 else round(v, 6) if isinstance(v, float) else v)
                                       for v in linha).encode())
    return digest.hexdigest()


def distribuicao_por_linha(p):
    """Veículos por linha da frota sintética (determinística; forma medida na coleta real)."""
    from collections import Counter

    por_linha = sorted(Counter(l for _, l in _frota(p)).values())
    if not por_linha:
        return {}
    return {"linhas_com_veiculos": len(por_linha), "mediana": por_linha[len(por_linha) // 2],
            "p95": por_linha[min(len(por_linha) - 1, math.ceil(0.95 * len(por_linha)) - 1)], "maximo": por_linha[-1],
            "linhas_sem_veiculo": p.linhas - len(por_linha)}


def medir_base(engine):
    """Tamanho por tabela (information_schema após ANALYZE), distribuição por ano e esquema."""
    with engine.connect() as c:
        for tabela in TABELAS:
            c.execute(text(f"ANALYZE TABLE {tabela}")).fetchall()
        tabelas = {t: {"linhas_estimadas": int(r or 0), "dados_gb": round(float(d) / 2**30, 3),
                       "indices_gb": round(float(i) / 2**30, 3)}
                   for t, r, d, i in c.execute(text(
                       "SELECT table_name, table_rows, data_length, index_length FROM information_schema.tables "
                       "WHERE table_schema = DATABASE() ORDER BY data_length + index_length DESC"))}
        por_ano = {str(a): {"ciclos": int(n), "ciclos_falha": int(f), "registros_gps": int(b or 0)}
                   for a, n, f, b in c.execute(text(
                       "SELECT YEAR(prevista_em), COUNT(*), SUM(estado = 'FALHA'), SUM(novos_persistidos) "
                       "FROM execucoes_coleta GROUP BY YEAR(prevista_em) ORDER BY 1"))}
        por_hora = {int(h): int(b or 0) for h, b in c.execute(text(
            "SELECT HOUR(CONVERT_TZ(prevista_em, '+00:00', '-03:00')), SUM(novos_persistidos) "
            "FROM execucoes_coleta GROUP BY 1 ORDER BY 1"))}
        esquema = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
        versao = c.execute(text("SELECT VERSION()")).scalar()
    total = sum(t["dados_gb"] + t["indices_gb"] for t in tabelas.values())
    return {"mysql": versao, "esquema_alembic": esquema, "tabelas": tabelas, "gb_total": round(total, 2),
            "distribuicao": {"por_ano": por_ano, "registros_gps_por_hora_sp": por_hora}}


# --- CLI ------------------------------------------------------------------------------------

def _git():
    raiz = Path(__file__).resolve().parents[1]
    executar = lambda *a: subprocess.run(["git", "-C", str(raiz), *a], capture_output=True, text=True).stdout.strip()  # noqa: E731
    return {"commit": executar("rev-parse", "HEAD"), "branch": executar("rev-parse", "--abbrev-ref", "HEAD"),
            "alteracoes_locais": executar("status", "--porcelain", "--", "scripts", "app", "migrations").splitlines()}


def _gravar_json(caminho, dados):
    texto = json.dumps(dados, ensure_ascii=False, indent=1, default=str)  # antes de abrir: falha não apaga
    Path(caminho).write_text(texto + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for nome, tipo in (("dias", float), ("veiculos", int), ("linhas", int), ("semente", int), ("lacunas_por_dia", int)):
        parser.add_argument(f"--{nome.replace('_', '-')}", type=tipo, default=None)
    parser.add_argument("--inicio", default=Parametros.inicio)
    parser.add_argument("--lote", type=int, default=Parametros.lote, help="Linhas por INSERT (memória)")
    parser.add_argument("--escala-calibrada", action="store_true",
                        help=f"Volume da US31-T01 (mês real de maio/2026): {ESCALA_CALIBRADA}")
    parser.add_argument("--perfil-plano", action="store_true",
                        help="Frota inteira o dia todo, sem o perfil horário medido em maio/2026")
    parser.add_argument("--estimar", action="store_true", help="Só projeta contagens e tamanho; não grava")
    parser.add_argument("--max-gb", type=float, default=None,
                        help="Recusa gerar se a estimativa com margem passar deste limite (além do disco livre)")
    parser.add_argument("--retomar", action="store_true", help="Continua um lote interrompido, sem duplicar dias")
    parser.add_argument("--processos", type=int, default=1,
                        help="Dias gerados em paralelo (MySQL); o conteúdo é o mesmo de 1 processo")
    parser.add_argument("--manifesto", default=None, help="Arquivo JSON do manifesto (atualizado a cada dia)")
    parser.add_argument("--registrar-interrupcao", action="store_true",
                        help="Não gera: grava no manifesto o estado INTERROMPIDO do lote (prefixo contíguo de dias)")
    parser.add_argument("--conferir", default=None, metavar="MANIFESTO",
                        help="Só confere a base contra o manifesto (T02B) e grava a conferência nele")
    args = parser.parse_args(argv)
    base = ESCALA_CALIBRADA if args.escala_calibrada else {}
    valores = {k: getattr(args, k) if getattr(args, k) is not None else base.get(k, getattr(Parametros, k))
               for k in ("dias", "veiculos", "linhas", "semente", "lacunas_por_dia")}
    p = Parametros(inicio=args.inicio, lote=args.lote, **valores,
                   perfil_horario=None if args.perfil_plano else PERFIL_HORARIO_MAIO_2026)
    estimativa = estimar(p)
    if args.estimar:
        print(json.dumps({"parametros": asdict(p), "estimativa": estimativa}, ensure_ascii=False, indent=1))
        return 0
    url = os.getenv("US31_HISTORICO_MYSQL_URL")
    if not url or "/us31_" not in url:
        raise SystemExit("Defina US31_HISTORICO_MYSQL_URL (MySQL local, base us31_*).")
    from app import create_app, db
    from flask_migrate import upgrade

    longo = {"connect_args": {"read_timeout": 7200, "write_timeout": 7200}}
    app = create_app({"SQLALCHEMY_DATABASE_URI": url, "MYSQL_SSL_CA": None, "SQLALCHEMY_ENGINE_OPTIONS": longo})
    if args.conferir:
        manifesto = json.loads(Path(args.conferir).read_text(encoding="utf-8"))
        t0 = time.perf_counter()
        with app.app_context():
            conferencia = conferir(db.engine, manifesto)
            conferencia["impressao_digital"] = impressao_digital(db.engine)
        manifesto["conferencia"] = {"executada_em": datetime.now(UTC).isoformat(),
                                    "segundos": round(time.perf_counter() - t0, 1), **conferencia}
        _gravar_json(args.conferir, manifesto)
        print(json.dumps({"ok": conferencia["ok"], "divergentes": [k for k, v in conferencia["itens"].items()
                                                                   if not v["ok"]]}, ensure_ascii=False))
        return 0 if conferencia["ok"] else 1
    manifesto = {"tarefa": "US31-T02B", "gerador": "scripts/gerar_historico.py", "versao_gerador": VERSAO_GERADOR,
                 "versao_dados": VERSAO, "sintetico": True, "parametros": asdict(p),
                 "escala": "CALIBRADA_US31_T01" if args.escala_calibrada else "REDUZIDA (não é o volume calibrado)",
                 "escala_calibrada": ESCALA_CALIBRADA, "estimativa": estimativa, "codigo": _git(),
                 "distribuicao_veiculos_por_linha": distribuicao_por_linha(p)}
    with app.app_context():
        exigir_base_descartavel(db.engine, permitir=True)
        if args.registrar_interrupcao:
            anterior = json.loads(Path(args.manifesto).read_text(encoding="utf-8")) if args.manifesto and \
                Path(args.manifesto).exists() else {}
            manifesto = {**anterior, **manifesto, **resumo_parcial(db.engine, p),
                         "registrado_em": datetime.now(UTC).isoformat()}
            manifesto["base"] = medir_base(db.engine)
            if args.manifesto:
                _gravar_json(args.manifesto, manifesto)
            print(json.dumps({k: manifesto[k] for k in ("estado", "dias_contiguos", "dias_total", "contagens")}))
            return 0
        manifesto["recursos"], motivo = capacidade(estimativa, _disco_livre_gb(db.engine), args.max_gb)
        if motivo:
            manifesto.update(estado="AGUARDANDO_INFRAESTRUTURA", motivo=motivo)
            if args.manifesto:
                _gravar_json(args.manifesto, manifesto)
            print(json.dumps({k: manifesto[k] for k in ("estado", "motivo", "recursos")}, ensure_ascii=False))
            return 3
        upgrade()
        manifesto["estado"], manifesto["iniciado_em"] = "EM_ANDAMENTO", datetime.now(UTC).isoformat()
        t0 = time.perf_counter()

        acumulado = dict.fromkeys(TABELAS, 0)

        def progresso(dia, contagens):
            for t in TABELAS:
                acumulado[t] += contagens[t]
            segundos = round(time.perf_counter() - t0, 1)
            manifesto["progresso"] = {"dias_concluidos": contagens["dias_concluidos"],
                                      "dias_total": contagens["dias_total"], "ultimo_dia_gravado": dia.date().isoformat(),
                                      "gravados_nesta_execucao": dict(acumulado), "segundos": segundos}
            if contagens["dias_concluidos"] % 10 == 0 or contagens["dias_concluidos"] == contagens["dias_total"]:
                print(f"{contagens['dias_concluidos']}/{contagens['dias_total']} dias, registros_gps="
                      f"{acumulado['registros_gps']}, t={segundos}s", flush=True)
                if args.manifesto:
                    _gravar_json(args.manifesto, manifesto)

        try:
            resultado = gerar(db.engine, p, permitir=True, retomar=args.retomar, ao_dia=progresso,
                              processos=args.processos)
        except KeyboardInterrupt:
            manifesto.update(resumo_parcial(db.engine, p), interrompido_em=datetime.now(UTC).isoformat())
            if args.manifesto:
                _gravar_json(args.manifesto, manifesto)
            print("INTERROMPIDO: retome com --retomar (os dias completos não são regravados)", flush=True)
            return 130
        manifesto.update(resultado, estado="CONCLUIDO", concluido_em=datetime.now(UTC).isoformat())
        manifesto["base"] = medir_base(db.engine)
    if args.manifesto:
        _gravar_json(args.manifesto, manifesto)
    print(json.dumps({k: manifesto[k] for k in ("estado", "contagens", "segundos")}, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
