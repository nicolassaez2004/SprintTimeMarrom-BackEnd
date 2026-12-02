"""Ponto de entrada app.py: leitura de FLASK_DEBUG sem iniciar o servidor."""

import importlib.util
from pathlib import Path

import pytest

from app.config import Config

ENTRADA = Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture
def entrada(monkeypatch):
    # app.py cria a aplicação ao ser importado; SQLite em memória evita depender do .env.
    monkeypatch.setattr(Config, "SQLALCHEMY_DATABASE_URI", "sqlite://")
    spec = importlib.util.spec_from_file_location("app_entrada", ENTRADA)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


@pytest.mark.parametrize("valor, esperado", [
    ("true", True), ("True", True), ("1", True), ("sim", True),
    ("false", False), ("0", False), ("", False),
])
def test_modo_debug_aceita_formas_usuais(entrada, monkeypatch, valor, esperado):
    monkeypatch.setenv("FLASK_DEBUG", valor)
    assert entrada.modo_debug() is esperado


def test_modo_debug_desligado_sem_variavel(entrada, monkeypatch):
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    assert entrada.modo_debug() is False


def test_modo_debug_invalido_cita_a_variavel(entrada, monkeypatch):
    monkeypatch.setenv("FLASK_DEBUG", "talvez")
    with pytest.raises(ValueError, match="^FLASK_DEBUG: valor booleano inválido"):
        entrada.modo_debug()
