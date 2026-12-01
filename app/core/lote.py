"""Aplicação para processos em lote (tarefas agendadas, conferências, arquivamento).

A API mantém os limites da US27-T03 (``read_timeout`` 15 s e
``max_execution_time`` 15000 ms por sessão, aplicados em ``create_app``). Um
processo em lote lê dias inteiros — por exemplo, a conferência da US09-T03 faz
um único SELECT em streaming do dia — e seria interrompido por esse limite
(MySQL 3024). Aqui só a sessão do processo em lote muda; nenhuma configuração
global do MySQL é alterada. Em SQLite não há opções do PyMySQL a aplicar.
"""

from sqlalchemy.engine import make_url

# 10 min sem resposta do servidor ainda é falha; o limite por consulta é removido
# apenas na sessão deste processo (SET SESSION, não SET GLOBAL).
CONNECT_ARGS_LOTE = {
    "connect_timeout": 10,
    "read_timeout": 600,
    "write_timeout": 600,
    "init_command": "SET SESSION max_execution_time=0",
}


def opcoes_engine_lote(uri, opcoes=None):
    """Opções do engine para lote, ou ``opcoes`` intactas se o banco não for MySQL.

    Valores explícitos em ``opcoes['connect_args']`` prevalecem.
    """
    if not uri or make_url(uri).get_backend_name() != "mysql":
        return opcoes
    opcoes = dict(opcoes or {})
    opcoes["connect_args"] = {**CONNECT_ARGS_LOTE, **(opcoes.get("connect_args") or {})}
    opcoes.setdefault("pool_pre_ping", True)
    return opcoes


def criar_app_lote(config_extra=None):
    """``create_app`` com os timeouts de lote quando o banco efetivo é MySQL."""
    from app import create_app
    from app.config import Config

    extra = dict(config_extra or {})
    uri = extra.get("SQLALCHEMY_DATABASE_URI") or Config.SQLALCHEMY_DATABASE_URI
    opcoes = opcoes_engine_lote(uri, extra.get("SQLALCHEMY_ENGINE_OPTIONS"))
    if opcoes is not None:
        extra["SQLALCHEMY_ENGINE_OPTIONS"] = opcoes
    return create_app(extra or None)
