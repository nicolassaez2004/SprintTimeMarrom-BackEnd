"""US31-T03/T04B: metas da US27 e da US29 medidas AO MESMO TEMPO sobre o histórico sintético.

Sobre a base gerada por ``scripts/gerar_historico.py`` (US31-T02B), com o manifesto em
``docs/desempenho/US31-T02B-manifesto.json``:

- US27: os mesmos 50 usuários de ``tests/carga/cenario.py`` (HTTP real no waitress, mesma mistura
  /series + /indicadores + /api/saude, períodos de 1 dia a 12 meses espalhados por TODO o histórico,
  do mais antigo ao mais recente; cada resposta 200 conferida contra filtros e massa);
- US29: o coletor de produção gravando na mesma base, alimentado pela fonte simulada com o volume da
  frota e falhas injetadas (``tests/carga/coletor_com_falhas.py``); ao final, ``medir_gravacao``
  (gravação confirmada em até 60 s em 99% dos ciclos), retentativas, lacunas e deduplicação;
- integridade: assinatura do histórico sintético (contagens e CRC32 agregado) antes e depois.

Executar na raiz do backend:
    US31_HISTORICO_MYSQL_URL=mysql+pymysql://root@127.0.0.1:3431/us31_historico \\
        python -m tests.carga.historico_us31 --rotulo T03
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlparse

import psutil

from tests.carga import cenario

RAIZ = Path(__file__).resolve().parents[2]
UTC = timezone.utc


def tamanho_base(url):
    with cenario.conectar(url) as c, c.cursor() as cur:
        cur.execute("SELECT table_name, table_rows, ROUND((data_length+index_length)/1073741824,2) "
                    "FROM information_schema.tables WHERE table_schema=DATABASE() ORDER BY 3 DESC LIMIT 8")
        tabelas = {t: {"linhas_estimadas": int(r or 0), "gb": float(g or 0)} for t, r, g in cur.fetchall()}
        cur.execute("SELECT @@datadir")
        pasta = cur.fetchone()[0]
    livre = round(shutil.disk_usage(pasta).free / 2**30, 1) if Path(pasta).exists() else None
    return {"tabelas": tabelas, "gb_total": round(sum(t["gb"] for t in tabelas.values()), 2), "disco_livre_gb": livre}


def assinatura_historico(url, manifesto):
    """Contagens e CRC32 agregado das linhas do histórico gerado: iguais antes e depois do ensaio =
    a coleta simultânea não alterou nem duplicou nenhum dado bruto ou tratado já gravado."""
    ultimo_bruto = manifesto["ids_brutos"][1]
    consultas = {
        "registros_gps": ("SELECT COUNT(*), SUM(CRC32(CONCAT_WS('|', id, execucao_id, prefixo_origem, linha_origem, "
                          "horario_gps, latitude, longitude))) FROM registros_gps WHERE id <= %s", (ultimo_bruto,)),
        "observacoes_tratadas": ("SELECT COUNT(*), SUM(CRC32(CONCAT_WS('|', id, bruto_id, valida, linha_codigo))) "
                                 "FROM observacoes_tratadas WHERE bruto_id <= %s", (ultimo_bruto,)),
        "execucoes_coleta": ("SELECT COUNT(*), SUM(CRC32(CONCAT_WS('|', id, prevista_em, estado, novos_persistidos, "
                             "lacuna_id))) FROM execucoes_coleta WHERE prevista_em < %s",
                             (datetime.fromisoformat(manifesto["intervalo_utc"][1]).replace(tzinfo=None),)),
        "indicadores_operacionais": ("SELECT COUNT(*), SUM(CRC32(CONCAT_WS('|', id, valor, periodo_inicio))) "
                                     "FROM indicadores_operacionais", ()),
        "lacunas_coleta": ("SELECT COUNT(*), SUM(CRC32(CONCAT_WS('|', id, inicio, fim, causa))) FROM lacunas_coleta "
                           "WHERE inicio < %s", (datetime.fromisoformat(manifesto["intervalo_utc"][1]).replace(tzinfo=None),)),
    }
    with cenario.conectar(url) as c, c.cursor() as cur:
        resultado = {}
        for nome, (sql, args) in consultas.items():
            cur.execute(sql, args)
            n, soma = cur.fetchone()
            resultado[nome] = {"linhas": int(n), "crc32_soma": int(soma or 0)}
    return resultado


class AmostradorColetor:
    """CPU e memória do processo coletor a cada 1 s (o Amostrador da US27 cobre API, MySQL e cliente)."""

    def __init__(self, pid):
        self.processo, self.amostras, self.parar = psutil.Process(pid), [], threading.Event()
        self.thread = threading.Thread(target=self._laco, daemon=True)

    def _laco(self):
        self.processo.cpu_percent(None)
        while not self.parar.wait(1):
            try:
                self.amostras.append((self.processo.cpu_percent(None), self.processo.memory_info().rss / 2**20))
            except psutil.Error:
                return

    def resumo(self):
        if not self.amostras:
            return None
        cpu, rss = zip(*self.amostras)
        return {"cpu_pct": {"media": round(sum(cpu) / len(cpu), 1), "maximo": max(cpu)},
                "rss_mb": {"media": round(sum(rss) / len(rss), 1), "maximo": round(max(rss), 1)}}


def medir_coleta(url, inicio, fim, ultimo_bruto_historico):
    from app import create_app, db
    from app.models import ExecucaoColeta, LacunaColeta
    from app.monitoramento.metricas import medir_gravacao

    app = create_app({"SQLALCHEMY_DATABASE_URI": url.render_as_string(hide_password=False), "MYSQL_SSL_CA": None,
                      "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"read_timeout": 600}}})
    with app.app_context():
        try:
            medicao = medir_gravacao(inicio, fim)
            ciclos = ExecucaoColeta.query.filter(ExecucaoColeta.iniciada_em >= inicio,
                                                 ExecucaoColeta.iniciada_em < fim).all()
            duracoes = sorted(c.duracao_gravacao_ms for c in ciclos if c.duracao_gravacao_ms is not None)
            lacunas = LacunaColeta.query.filter(LacunaColeta.inicio >= inicio - timedelta(minutes=1)).all()
            novos = db.session.execute(db.text(
                "SELECT COUNT(*), COUNT(DISTINCT prefixo_origem, horario_gps), SUM(horario_gps IS NULL) "
                "FROM registros_gps WHERE id > :u"), {"u": ultimo_bruto_historico}).one()
            tentativas = {}
            for c in ciclos:
                tentativas[c.tentativas] = tentativas.get(c.tentativas, 0) + 1
            return {
                **{k: (float(v) if hasattr(v, "is_finite") else v) for k, v in medicao.items()},
                "ciclos_por_tentativas": dict(sorted(tentativas.items())),
                "ciclos_com_retentativa": sum(1 for c in ciclos if (c.tentativas or 1) > 1),
                "maximo_de_tentativas": max((c.tentativas for c in ciclos), default=None),
                "ciclos": [{"prevista_em": c.prevista_em.isoformat() if c.prevista_em else None, "estado": c.estado,
                            "tentativas": c.tentativas, "recebidos": c.recebidos, "novos": c.novos_persistidos,
                            "gravacao_ms": c.duracao_gravacao_ms, "erro": c.erro, "lacuna": c.lacuna_id}
                           for c in sorted(ciclos, key=lambda c: c.iniciada_em)],
                "recebidos": sum(c.recebidos or 0 for c in ciclos),
                "registros_gravados": sum(c.novos_persistidos or 0 for c in ciclos),
                "deduplicacao": {"gravados_desde_o_inicio": int(novos[0]), "pares_prefixo_horario_distintos": int(novos[1]),
                                 "sem_horario_gps": int(novos[2] or 0),
                                 "repetidos_descartados": sum((c.recebidos or 0) - (c.novos_persistidos or 0)
                                                              for c in ciclos if c.estado == "OK")},
                "gravacao_ms": {"p50": cenario.percentil(duracoes, 50), "p95": cenario.percentil(duracoes, 95),
                                "p99": cenario.percentil(duracoes, 99), "max": duracoes[-1] if duracoes else None},
                "lacunas_registradas": [{"inicio": l.inicio.isoformat(), "fim": l.fim.isoformat() if l.fim else None,
                                         "causa": l.causa} for l in lacunas],
            }
        finally:
            db.session.remove()
            db.engine.dispose()


def idade(m):
    """Ano do início do período consultado (/series e /indicadores) ou do mês do painel de saúde."""
    q = parse_qs(urlparse(m["url"]).query)
    return (q.get("inicio") or q.get("mes") or ["?"])[0][:4]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rotulo", default="T03")
    parser.add_argument("--duracao", type=int, default=960, help="Segundos medidos (cobre as falhas dos minutos 5–15)")
    parser.add_argument("--aquecimento", type=int, default=30)
    parser.add_argument("--manifesto", type=Path, default=RAIZ / "docs/desempenho/US31-T02B-manifesto.json")
    parser.add_argument("--parcial", action="store_true",
                        help="Aceita massa INTERROMPIDA (prefixo contíguo): o relatório NÃO comprova cinco anos")
    args = parser.parse_args(argv)
    url = cenario.validar_url(os.getenv("US31_HISTORICO_MYSQL_URL"), prefixo="us31_")
    manifesto = json.loads(args.manifesto.read_text(encoding="utf-8"))
    aceitos = ("CONCLUIDO", "INTERROMPIDO") if args.parcial else ("CONCLUIDO",)
    if manifesto.get("estado") not in aceitos:
        raise SystemExit(f"manifesto em estado {manifesto.get('estado')}: a massa não está completa")
    dias_massa = (datetime.fromisoformat(manifesto["intervalo_utc"][1])
                  - datetime.fromisoformat(manifesto["intervalo_utc"][0])).days
    cobertura = {"estado_da_massa": manifesto["estado"], "dias_no_ensaio": dias_massa,
                 "dias_exigidos_us31": 1826, "comprova_cinco_anos": manifesto["estado"] == "CONCLUIDO"
                 and dias_massa >= 1826 and manifesto.get("escala") == "CALIBRADA_US31_T01"}
    from scripts.gerar_historico import linhas_sinteticas

    p = manifesto["parametros"]
    linhas = linhas_sinteticas(p["linhas"])
    com_parada = linhas[:p.get("linhas_com_parada", 0)]
    inicio_dados, fim_dados = (datetime.fromisoformat(t) for t in manifesto["intervalo_utc"])
    saida = RAIZ / "docs/desempenho" / f"US31-{args.rotulo}.json"
    estado = Path(os.getenv("US31_ESTADO_COLETA") or RAIZ / "instance") / f"us31-coleta-{args.rotulo}"
    relatorio = {"tarefa": f"US31-{args.rotulo}", "executado_em": datetime.now(UTC).isoformat(),
                 "dados": "SINTÉTICOS, MySQL local isolado; fonte de coleta simulada (sem a API real da SPTrans)",
                 "cobertura_do_historico": cobertura,
                 "base": {"manifesto": str(args.manifesto.relative_to(RAIZ)), "escala": manifesto.get("escala"),
                          "intervalo_utc": manifesto["intervalo_utc"], "contagens": manifesto["contagens"],
                          **tamanho_base(url)},
                 "ambiente": cenario.versoes(url)}
    antes = assinatura_historico(url, manifesto)
    porta = cenario.porta_livre()
    with open(saida.with_suffix(".log"), "wb") as log:
        api = cenario.iniciar_api(url, porta, 16, log)
        coletor = subprocess.Popen([sys.executable, "-m", "tests.carga.coletor_com_falhas",
                                    url.render_as_string(hide_password=False), str(estado)],
                                   cwd=RAIZ, stdout=log, stderr=subprocess.STDOUT,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1", "MYSQL_SSL_CA": ""})
        inicio_coleta = datetime.now(UTC)
        amostra_coletor = AmostradorColetor(coletor.pid)
        amostra_coletor.thread.start()
        try:
            cenario.zerar_digests(url)
            status_antes = cenario.status_mysql(url)
            amostrador = cenario.Amostrador(url, api.pid)
            carga = cenario.Carga(porta, 50, args.duracao, args.aquecimento, linhas, com_parada, fim_dados, 31,
                                  dias_historico=(fim_dados - inicio_dados).days)
            medicoes = carga.executar(amostrador)
            status_depois = cenario.status_mysql(url)
            mais_caras = cenario.digests(url, limite=10)
        finally:
            fim_coleta = datetime.now(UTC)
            amostra_coletor.parar.set()
            coletor.send_signal(2)  # SIGINT: o worker encerra o ciclo de forma limpa (como no systemd)
            api.terminate()
            for proc in (coletor, api):
                try:
                    proc.wait(90)
                except subprocess.TimeoutExpired:
                    proc.kill()
    estaveis = [m for m in medicoes if m["t"] >= args.aquecimento]
    geral = cenario.resumo(estaveis)
    rec = cenario.recursos(amostrador.amostras, args.aquecimento)
    resultado_us27, motivos = cenario.classificar(geral, rec.get("cliente_cpu_pct"), estaveis)
    coleta = medir_coleta(url, inicio_coleta + timedelta(seconds=30), fim_coleta - timedelta(seconds=30),
                          manifesto["ids_brutos"][1])
    depois = assinatura_historico(url, manifesto)
    lidas = status_depois["Innodb_buffer_pool_read_requests"] - status_antes["Innodb_buffer_pool_read_requests"]
    disco = status_depois["Innodb_buffer_pool_reads"] - status_antes["Innodb_buffer_pool_reads"]
    relatorio.update({
        "cenario": {"usuarios": 50, "duracao_s": args.duracao, "aquecimento_s": args.aquecimento,
                    "consultas": "mistura da US27 (72% /series, 18% /indicadores, 10% /api/saude), períodos de "
                                 "1 dia a 12 meses espalhados por todo o histórico; 25% das /series por parada",
                    "servidor": "waitress, 16 threads, 1 processo", "cache": "aplicação sem cache; buffer pool InnoDB",
                    "coleta": "worker de produção (US29) + fonte simulada com o volume da frota e falhas injetadas",
                    "usuarios_ip": "um IP por usuário via X-Forwarded-For de proxy confiável; pausa 1,2–2,2 s "
                                   "(abaixo de 60/min por IP, sem 429 artificial)"},
        "us27": {"resultado": resultado_us27, "motivos": motivos, "geral": geral,
                 "concorrencia_obtida": cenario.concorrencia(estaveis, args.aquecimento,
                                                             args.aquecimento + args.duracao),
                 "por_rota": cenario.agrupar(estaveis, lambda m: m["rota"]),
                 "por_periodo_dias": cenario.agrupar([m for m in estaveis if m["rota"] == "/series"], lambda m: m["dias"]),
                 "por_ano_consultado": cenario.agrupar(estaveis, idade),
                 "mais_lentas": sorted(({k: m[k] for k in ("url", "status", "ms", "servidor")} for m in estaveis),
                                       key=lambda m: -m["ms"])[:10]},
        "us29": coleta,
        "integridade_historico": {"antes": antes, "depois": depois, "preservado": antes == depois},
        "recursos": {**rec, "coletor": amostra_coletor.resumo()},
        "mysql": {"conexoes_max_usadas": status_depois["Max_used_connections"],
                  "buffer_pool_acerto_pct": round(100 * (1 - disco / lidas), 3) if lidas else None,
                  "leituras_de_disco": disco,
                  "tmp_em_disco": status_depois["Created_tmp_disk_tables"] - status_antes["Created_tmp_disk_tables"]},
        "sql_mais_caro": mais_caras,
    })
    saida.write_text(json.dumps(relatorio, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"us27": resultado_us27, "p95": geral["p95_ms"], "p99": geral["p99_ms"], "erros": geral["erros"],
                      "us29_pct_ate_60s": coleta.get("percentual_ate_60s_sem_falhas_da_fonte"),
                      "historico_preservado": antes == depois, "saida": str(saida)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
