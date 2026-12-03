"""Coletor contínuo do Observa SP neste servidor: BusCollector real da SPTrans numa base SQLite.

O lock singleton do projeto é exclusivo do MySQL (GET_LOCK); aqui um único serviço systemd
garante um coletor só. O disco do servidor é pequeno, então os registros brutos com mais de
RETER_MINUTOS são apagados: a base serve o mapa ao vivo, não o histórico.
"""
import logging, os, threading, time
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, text

from app import create_app, db
import app.coleta.bus_collector as bc
from app.coleta.resiliencia import executar_worker

RETER_MINUTOS = int(os.getenv("OBSERVA_RETER_MINUTOS", "15"))


class LockLocal:
    def __init__(self, engine, **_): pass
    def adquirir(self): return True
    def ativo(self): return True
    def liberar(self): pass


bc.LockColetor = LockLocal
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = create_app({"SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 30}}})

with app.app_context():
    assert db.engine.dialect.name == "sqlite"

    @event.listens_for(db.engine, "connect")
    def _pragmas(conexao, _):
        conexao.execute("PRAGMA journal_mode=WAL")
        conexao.execute("PRAGMA synchronous=NORMAL")

    db.create_all()


def podar():
    while True:
        time.sleep(60)
        try:
            with app.app_context():
                limite = datetime.now(timezone.utc) - timedelta(minutes=RETER_MINUTOS)
                apagados = db.session.execute(text("DELETE FROM registros_gps WHERE coletado_em < :l"),
                                              {"l": limite.replace(tzinfo=None)}).rowcount
                db.session.commit()
                db.session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                logging.info("poda: %s registros com mais de %s min apagados", apagados, RETER_MINUTOS)
        except Exception:
            logging.exception("falha na poda")


threading.Thread(target=podar, daemon=True).start()
with app.app_context():
    executar_worker()
