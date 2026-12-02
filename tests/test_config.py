"""Leitura e validação das variáveis de ambiente em app.config."""

import pytest

from app.config import Config, ler_booleano, ler_inteiro_positivo


@pytest.mark.parametrize("valor, esperado", [
    (None, False), ("", False), ("0", False), ("false", False), ("não", False), ("off", False),
    ("1", True), ("true", True), ("TRUE", True), (" sim ", True), ("on", True),
])
def test_ler_booleano_aceita_formas_usuais(valor, esperado):
    assert ler_booleano(valor) is esperado


def test_ler_booleano_invalido_cita_a_variavel():
    with pytest.raises(ValueError, match="^S3_ARQUIVAMENTO_HABILITADO: valor booleano inválido"):
        ler_booleano("talvez", "S3_ARQUIVAMENTO_HABILITADO")
    with pytest.raises(ValueError, match="^valor booleano inválido"):
        ler_booleano("talvez")


@pytest.mark.parametrize("valor, esperado", [(None, 5), ("", 5), ("  ", 5), ("1", 1), (" 8 ", 8)])
def test_ler_inteiro_positivo_usa_padrao_quando_vazio(valor, esperado):
    assert ler_inteiro_positivo(valor, "S3_TENTATIVAS", 5) == esperado


@pytest.mark.parametrize("valor, mensagem", [
    ("cinco", "S3_TENTATIVAS deve ser um inteiro"),
    ("2.5", "S3_TENTATIVAS deve ser um inteiro"),
    ("0", "S3_TENTATIVAS deve ser maior ou igual a 1"),
    ("-3", "S3_TENTATIVAS deve ser maior ou igual a 1"),
])
def test_ler_inteiro_positivo_recusa_valor_invalido(valor, mensagem):
    with pytest.raises(ValueError, match=mensagem):
        ler_inteiro_positivo(valor, "S3_TENTATIVAS", 5)


def test_tentativas_s3_padrao_e_inteiro_positivo():
    assert isinstance(Config.S3_TENTATIVAS, int) and Config.S3_TENTATIVAS >= 1
