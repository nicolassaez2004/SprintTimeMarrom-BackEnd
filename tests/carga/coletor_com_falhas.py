"""US31-T03: coletor de produção da US29 contra uma FONTE SIMULADA, com falhas injetadas.

Mesmo processo de produção (``app.coleta.resiliencia.executar_worker``: retentativas com espera
crescente, lacuna registrada, retomada, deduplicação por prefixo e horário GPS, gravação no MySQL),
com uma única troca: o cliente SPTrans é substituído por ``FonteSimulada``, que responde no formato
de ``GET /Posicao`` com o volume medido na coleta real (US31-T01: 10.727 veículos por ciclo em
2.121 linhas; ≈ 70% de posições novas a cada ciclo, o resto repete o horário anterior). Nenhuma
requisição vai à API real da SPTrans.

Roteiro de falhas (minutos desde o início do processo; um ciclo a cada 30 s):
- minutos 5 e 15: o primeiro ciclo do minuto falha 2 vezes (HTTP 503) e se recupera na 3ª tentativa;
- minuto 10: o primeiro ciclo falha 5 vezes e se recupera na 6ª (limite de 5 novas tentativas);
- minuto 7: queda total — todas as tentativas falham, o ciclo vira FALHA e a lacuna é registrada.

Uso: ``python -m tests.carga.coletor_com_falhas <url-mysql-local-us31_*> <pasta-de-estado>``.
"""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import random
import sys
import threading
import time

from app.integrations.sptrans import SPTransHTTPError

VEICULOS = int(os.getenv("US31_FONTE_VEICULOS", "10727"))
LINHAS = int(os.getenv("US31_FONTE_LINHAS", "2121"))
FRACAO_NOVOS = 0.70
QUEDA = (7, 8)
RECUPERA_APOS = {5: 2, 10: 5, 15: 2}


class FonteSimulada:
    """Substitui ``SPTransClient`` no worker: mesma interface usada pelo ciclo resiliente."""

    veiculos, linhas = VEICULOS, LINHAS
    _lock = threading.Lock()

    @classmethod
    def reiniciar(cls, inicio=None, semente=31):
        cls.inicio = time.monotonic() if inicio is None else inicio
        cls._aleatorio = random.Random(semente)
        cls._ultimo_ta = {}
        cls._plano = {"falhas_restantes": 0, "minutos_usados": set()}

    def __init__(self, *args, **kwargs):
        pass

    def fechar(self):
        pass

    @classmethod
    def _falhar(cls, minuto):
        if QUEDA[0] <= minuto < QUEDA[1]:
            return True
        plano = cls._plano
        if minuto in RECUPERA_APOS and minuto not in plano["minutos_usados"]:
            plano["minutos_usados"].add(minuto)
            plano["falhas_restantes"] = RECUPERA_APOS[minuto]
        if plano["falhas_restantes"]:
            plano["falhas_restantes"] -= 1
            return True
        return False

    def buscar_todas_posicoes(self):
        with self._lock:
            minuto = int((time.monotonic() - self.inicio) // 60)
            if self._falhar(minuto):
                raise SPTransHTTPError("/Posicao", 503)
            agora = datetime.now(timezone.utc).replace(microsecond=0)
            aleatorio, linhas = self._aleatorio, {}
            for v in range(self.veiculos):
                anterior = self._ultimo_ta.get(v)
                if anterior is None or aleatorio.random() < FRACAO_NOVOS:
                    ta = agora - timedelta(seconds=aleatorio.randint(1, 25))
                    ta = max(ta, anterior + timedelta(seconds=1)) if anterior else ta
                    self._ultimo_ta[v] = ta
                linha = v % self.linhas
                linhas.setdefault(linha, []).append({
                    "p": 60000 + v, "a": True, "ta": self._ultimo_ta[v].strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "py": round(-23.55 + aleatorio.uniform(-0.2, 0.2), 6),
                    "px": round(-46.63 + aleatorio.uniform(-0.2, 0.2), 6)})
            return {"hr": agora.strftime("%H:%M"), "l": [
                {"c": f"S{n:04d}-10", "cl": 40000 + n, "sl": 1 + n % 2, "lt0": "SIMULADA", "lt1": "US31",
                 "qv": len(vs), "vs": vs} for n, vs in linhas.items()]}


def main(url, estado):
    if "@127.0.0.1" not in url and "@localhost" not in url:
        raise SystemExit("só MySQL local")
    os.environ["DATABASE_URL"] = url
    from app import create_app
    from app.coleta import bus_collector

    FonteSimulada.reiniciar()
    bus_collector.SPTransClient = FonteSimulada  # o worker importa o cliente deste módulo a cada execução
    app = create_app({"SQLALCHEMY_DATABASE_URI": url, "MYSQL_SSL_CA": None, "COLETA_STATE_DIR": str(estado),
                      "SPTRANS_TOKEN": "fonte-simulada-sem-rede"})
    with app.app_context():
        from app.coleta.resiliencia import executar_worker

        return executar_worker()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], Path(sys.argv[2])))
