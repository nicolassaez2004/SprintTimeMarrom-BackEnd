"""Cliente S3 mínimo para objetos imutáveis, conferidos por SHA-256.

Credenciais: somente a cadeia padrão do boto3 (no EC2, a IAM Role da
instância). Nenhuma chave de acesso é aceita por parâmetro ou configuração.

Regras (as mesmas do FileStore local, ``app.storage``):

- Escrita condicional (``If-None-Match: *``): um objeto publicado nunca é
  sobrescrito. Conteúdo idêntico já publicado é aceito (idempotência);
  conteúdo diferente na mesma chave é erro (``ObjetoDivergente``).
- O S3 valida o SHA-256 enviado em ``x-amz-checksum-sha256`` ao receber o
  objeto; depois, ``HeadObject`` com ``ChecksumMode=ENABLED`` confirma o
  checksum e o tamanho gravados. ``verificar_conteudo`` relê os bytes em blocos.
- Envio em uma única requisição a partir do arquivo (streaming, sem carregar o
  conteúdo em memória); limite do S3 de 5 GiB por requisição.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
from dataclasses import dataclass, replace

LIMITE_ENVIO_UNICO = 5 * 1024 ** 3
BLOCO_LEITURA = 8 * 1024 * 1024
_NAO_ENCONTRADO = {"404", "NoSuchKey", "NotFound"}
_JA_EXISTE = {"PreconditionFailed"}
_CONFLITO = {"ConditionalRequestConflict"}
_CHECKSUM_INVALIDO = {"BadDigest", "InvalidDigest", "XAmzContentChecksumMismatch", "XAmzContentSHA256Mismatch"}


class ErroS3(RuntimeError):
    """Falha de comunicação ou resposta inesperada do S3 (sem dados sensíveis)."""


class ConfiguracaoS3Invalida(ErroS3):
    pass


class ObjetoDivergente(ErroS3):
    """A chave já existe no bucket com conteúdo diferente: nunca sobrescrever."""


class IntegridadeRemotaFalhou(ErroS3):
    """O objeto gravado não confere com o SHA-256/tamanho esperados."""


@dataclass(frozen=True)
class ObjetoRemoto:
    chave: str
    sha256: str | None
    tamanho: int
    criado: bool = False


def _sha256_base64(digest_hex):
    return base64.b64encode(bytes.fromhex(digest_hex)).decode("ascii")


def _sha256_hex(valor_base64):
    try:
        bruto = base64.b64decode(valor_base64, validate=True)
    except (binascii.Error, ValueError):
        return None
    return bruto.hex() if len(bruto) == 32 else None


def _codigo(erro):
    resposta = getattr(erro, "response", None) or {}
    codigo = str((resposta.get("Error") or {}).get("Code") or "")
    status = (resposta.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return codigo, status


class S3Client:
    """Operações usadas pelo arquivamento: consultar, enviar, ler e listar."""

    def __init__(self, bucket, *, regiao=None, endpoint_url=None, tentativas=5, cliente=None):
        if not bucket:
            raise ConfiguracaoS3Invalida("S3_BUCKET não configurado")
        self.bucket = bucket
        if cliente is None:
            import boto3
            from botocore.config import Config

            cliente = boto3.session.Session().client(
                "s3", region_name=regiao or None, endpoint_url=endpoint_url or None,
                config=Config(
                    retries={"max_attempts": int(tentativas), "mode": "standard"},
                    connect_timeout=10, read_timeout=120,
                    # O SHA-256 é sempre informado por nós; o botocore não relê o corpo.
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        self._s3 = cliente

    @classmethod
    def da_configuracao(cls, config):
        """Instância a partir da configuração Flask; exige a integração habilitada."""
        if not config.get("S3_ARQUIVAMENTO_HABILITADO"):
            raise ConfiguracaoS3Invalida("Arquivamento S3 desabilitado (S3_ARQUIVAMENTO_HABILITADO)")
        return cls(config.get("S3_BUCKET"), regiao=config.get("S3_REGIAO"),
                   endpoint_url=config.get("S3_ENDPOINT_URL"),
                   tentativas=config.get("S3_TENTATIVAS") or 5)

    def _erro(self, operacao, erro):
        codigo, status = _codigo(erro)
        return ErroS3(f"{operacao} falhou ({codigo or type(erro).__name__}{f', HTTP {status}' if status else ''})")

    def consultar(self, chave):
        """Metadados do objeto (checksum SHA-256 e tamanho) ou None se ausente."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            r = self._s3.head_object(Bucket=self.bucket, Key=chave, ChecksumMode="ENABLED")
        except ClientError as erro:
            codigo, status = _codigo(erro)
            if codigo in _NAO_ENCONTRADO or status == 404:
                return None
            raise self._erro("HeadObject", erro) from None
        except BotoCoreError as erro:
            raise self._erro("HeadObject", erro) from None
        sha = None
        if r.get("ChecksumSHA256") and r.get("ChecksumType", "FULL_OBJECT") == "FULL_OBJECT":
            sha = _sha256_hex(r["ChecksumSHA256"])
        return ObjetoRemoto(chave, sha, int(r["ContentLength"]))

    def enviar_arquivo(self, caminho, chave, *, sha256, tamanho, tipo_conteudo, metadados=None):
        """Envia o arquivo em streaming; idempotente para o mesmo conteúdo."""
        with open(caminho, "rb") as corpo:
            return self._enviar(corpo, chave, sha256, tamanho, tipo_conteudo, metadados)

    def enviar_bytes(self, dados, chave, *, tipo_conteudo, metadados=None):
        return self._enviar(io.BytesIO(dados), chave, hashlib.sha256(dados).hexdigest(),
                            len(dados), tipo_conteudo, metadados)

    def _enviar(self, corpo, chave, sha256, tamanho, tipo_conteudo, metadados):
        from botocore.exceptions import BotoCoreError, ClientError

        if tamanho > LIMITE_ENVIO_UNICO:
            raise ErroS3(f"{chave}: {tamanho} bytes excede o envio único de 5 GiB")
        criado = True
        try:
            self._s3.put_object(
                Bucket=self.bucket, Key=chave, Body=corpo, ContentLength=tamanho,
                ContentType=tipo_conteudo, ChecksumSHA256=_sha256_base64(sha256),
                Metadata={**(metadados or {}), "sha256": sha256}, IfNoneMatch="*",
            )
        except ClientError as erro:
            codigo, status = _codigo(erro)
            if codigo in _JA_EXISTE or status == 412 or codigo in _CONFLITO or status == 409:
                criado = False  # já existe (ou escrita concorrente): conferir o que está lá
            elif codigo in _CHECKSUM_INVALIDO:
                raise IntegridadeRemotaFalhou(f"{chave}: o S3 rejeitou o SHA-256 enviado") from None
            else:
                raise self._erro("PutObject", erro) from None
        except BotoCoreError as erro:
            raise self._erro("PutObject", erro) from None
        remoto = self.consultar(chave)
        if remoto is None:
            raise IntegridadeRemotaFalhou(f"{chave}: objeto ausente após o envio")
        if remoto.sha256 != sha256 or remoto.tamanho != tamanho:
            if criado:
                raise IntegridadeRemotaFalhou(f"{chave}: checksum/tamanho remoto não confere")
            raise ObjetoDivergente(f"{chave}: já existe com outro conteúdo; não será sobrescrito")
        return replace(remoto, criado=criado)

    def verificar_conteudo(self, chave, sha256):
        """Relê o objeto em blocos de 8 MiB e confere o SHA-256 dos bytes."""
        from botocore.exceptions import BotoCoreError, ClientError

        digest, tamanho = hashlib.sha256(), 0
        try:
            corpo = self._s3.get_object(Bucket=self.bucket, Key=chave)["Body"]
            for bloco in corpo.iter_chunks(BLOCO_LEITURA):
                digest.update(bloco)
                tamanho += len(bloco)
        except (ClientError, BotoCoreError) as erro:
            raise self._erro("GetObject", erro) from None
        if digest.hexdigest() != sha256:
            raise IntegridadeRemotaFalhou(f"{chave}: bytes relidos não conferem com o SHA-256")
        return {"chave": chave, "sha256": sha256, "tamanho_bytes": tamanho}

    def ler_json(self, chave, *, limite=16 * 1024 * 1024):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            r = self._s3.get_object(Bucket=self.bucket, Key=chave)
            if int(r.get("ContentLength") or 0) > limite:
                raise ErroS3(f"{chave}: JSON maior que o limite de leitura")
            return json.loads(r["Body"].read())
        except (ClientError, BotoCoreError) as erro:
            raise self._erro("GetObject", erro) from None

    def listar(self, prefixo):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            for pagina in self._s3.get_paginator("list_objects_v2").paginate(
                    Bucket=self.bucket, Prefix=prefixo):
                for item in pagina.get("Contents", []):
                    yield item["Key"]
        except (ClientError, BotoCoreError) as erro:
            raise self._erro("ListObjectsV2", erro) from None
