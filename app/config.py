import os

from dotenv import load_dotenv

# Carrega as variaveis do arquivo .env
load_dotenv()


def validar_intervalo_coleta(valor):
    try:
        intervalo = int(valor)
    except (TypeError, ValueError) as error:
        raise ValueError("GPS_COLLECTION_INTERVAL_SECONDS deve ser um inteiro") from error
    if not 15 <= intervalo <= 60:
        raise ValueError("GPS_COLLECTION_INTERVAL_SECONDS deve estar entre 15 e 60")
    return intervalo


def ler_booleano(valor, nome=None):
    """Variável de ambiente booleana; vazio/ausente = False."""
    texto = (valor or "").strip().lower()
    if texto in ("", "0", "false", "nao", "não", "no", "off"):
        return False
    if texto in ("1", "true", "sim", "yes", "on"):
        return True
    prefixo = f"{nome}: " if nome else ""
    raise ValueError(f"{prefixo}valor booleano inválido: {valor!r}")


def ler_inteiro_positivo(valor, nome, padrao):
    """Variável de ambiente inteira e maior que zero; vazio/ausente = padrão."""
    texto = (valor or "").strip()
    if not texto:
        return padrao
    try:
        numero = int(texto)
    except ValueError as error:
        raise ValueError(f"{nome} deve ser um inteiro") from error
    if numero < 1:
        raise ValueError(f"{nome} deve ser maior ou igual a 1")
    return numero


class Config:
    # Sem lista explícita, cabeçalhos de IP são ignorados. Separar CIDRs por vírgula.
    INDICADORES_TRUSTED_PROXY_CIDRS = os.getenv("INDICADORES_TRUSTED_PROXY_CIDRS") or ""
    COLETA_STATE_DIR = os.getenv('COLETA_STATE_DIR') or None
    # Webhook (Discord/Slack/Teams) dos alertas da coleta; vazio = caixa interna.
    ALERTA_WEBHOOK_URL = os.getenv('ALERTA_WEBHOOK_URL') or None
    # Banco de dados
    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL")

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Certificado CA local para serviços MySQL remotos (por exemplo, Aiven).
    MYSQL_SSL_CA = os.getenv("MYSQL_SSL_CA")
    MUNICIPIO_GEOJSON = os.getenv("MUNICIPIO_GEOJSON")

    # API da SPTrans
    SPTRANS_API_URL = os.getenv(
        "SPTRANS_API_URL",
        "https://api.olhovivo.sptrans.com.br/v2.1"
    )

    SPTRANS_TOKEN = os.getenv("SPTRANS_TOKEN")

    # Endpoint de download GTFS da SPTrans. Pode ser substituído por ambiente.
    GTFS_SOURCE_URL = os.getenv("GTFS_SOURCE_URL") or (
        "https://www.sptrans.com.br/umbraco/Surface/PerfilDesenvolvedor/"
        "BaixarGTFS?memberName=sptrans"
    )
    GTFS_STORAGE_DIR = os.getenv("GTFS_STORAGE_DIR") or None
    GTFS_TASK_LOG_FILE = os.getenv("GTFS_TASK_LOG_FILE") or None
    # Manifesto para snapshots GeoJSON mensais; consulte data/infraestrutura/README.md.
    INFRAESTRUTURA_SNAPSHOT_MANIFEST = os.getenv("INFRAESTRUTURA_SNAPSHOT_MANIFEST") or None
    PROGRAMACAO_STORAGE_DIR = os.getenv("PROGRAMACAO_STORAGE_DIR") or None
    DOCUMENTOS_STORAGE_DIR = os.getenv("DOCUMENTOS_STORAGE_DIR") or None
    EXPORTACOES_DIR = os.getenv("EXPORTACOES_DIR") or None
    # Arquivamento dos Parquets diários (US09) no S3 — cópia separada dos brutos
    # (US32). Desabilitado por padrão. Credenciais: só a cadeia padrão do boto3
    # (IAM Role no EC2); nenhuma chave de acesso é lida daqui.
    S3_ARQUIVAMENTO_HABILITADO = ler_booleano(
        os.getenv("S3_ARQUIVAMENTO_HABILITADO"), "S3_ARQUIVAMENTO_HABILITADO")
    S3_BUCKET = os.getenv("S3_BUCKET") or None
    S3_REGIAO = os.getenv("S3_REGIAO") or None
    # Separa ambientes no mesmo bucket (ex.: producao, testes/<data>).
    S3_PREFIXO = os.getenv("S3_PREFIXO") or "producao"
    # Só para compatíveis com S3 em testes locais; vazio = endpoint da AWS.
    S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL") or None
    S3_TENTATIVAS = ler_inteiro_positivo(os.getenv("S3_TENTATIVAS"), "S3_TENTATIVAS", 5)

    # O processo coletor usa 30 s por padrão e aceita intervalo de 15 a 60 s.
    # Valor vazio no .env (como em .env.example) também usa o padrão.
    GPS_COLLECTION_INTERVAL_SECONDS = validar_intervalo_coleta(
        os.getenv("GPS_COLLECTION_INTERVAL_SECONDS") or "30"
    )

    # US06: clima por trecho. Token do INMET (pedido por e-mail ao INMET) e
    # acesso ao CGE ficam só no .env; sem eles a coleta registra INDISPONIVEL.
    INMET_API_URL = os.getenv("INMET_API_URL") or "https://apitempo.inmet.gov.br"
    INMET_TOKEN = os.getenv("INMET_TOKEN") or None
    CGE_API_URL = os.getenv("CGE_API_URL") or None
    # Estações do catálogo INMET consideradas (km do centro de São Paulo).
    CLIMA_RAIO_CATALOGO_KM = os.getenv("CLIMA_RAIO_CATALOGO_KM") or "60"
    # Distância máxima trecho → estação para usar a medição (decisão provisória
    # da US06-T03, pendente do PO). Além dela o vínculo fica FORA_DO_RAIO.
    CLIMA_RAIO_MAXIMO_M = os.getenv("CLIMA_RAIO_MAXIMO_M") or "25000"

    # US15-T01: lacuna máxima (s) entre as duas posições usadas para estimar
    # uma passagem. Padrão adotado em 24/11/2026: 120 s (4 ciclos de 30 s), o
    # valor conferido nos 20 casos da US15-T04 (docs/US15-T01.md).
    PASSAGEM_LACUNA_MAXIMA_SEG = os.getenv("PASSAGEM_LACUNA_MAXIMA_SEG") or "120"

    # Decisões do PO de 2026-12-02 (docs/decisoes-po-2026-12-02.md). Os módulos
    # continuam tratando None como "indefinido" (409/NULL/PENDENTE), sem inventar valor.
    # US19-T02: intervalo máximo (s) entre a chegada de uma viagem e a partida
    # seguinte do mesmo veículo: 30 min.
    PROPAGACAO_INTERVALO_MAXIMO_SEG = os.getenv("PROPAGACAO_INTERVALO_MAXIMO_SEG") or "1800"
    # US19-T03: métrica mensal do aumento de atraso por trecho: MEDIA.
    PROPAGACAO_RANKING_METRICA = os.getenv("PROPAGACAO_RANKING_METRICA") or "MEDIA"

    # US08-T01: regras pendentes do PO (docs/US08-T01.md). Vazio = indefinido:
    # a lacuna herda a da estimativa da US15-T01; sem os dois limites de
    # velocidade as amostras ficam PENDENTE, nunca válidas por omissão.
    VELOCIDADE_LACUNA_MAXIMA_SEG = os.getenv("VELOCIDADE_LACUNA_MAXIMA_SEG") or None
    # Decisão do PO (2026-12-02): faixa plausível 1–80 km/h.
    VELOCIDADE_MINIMA_KMH = os.getenv("VELOCIDADE_MINIMA_KMH") or "1"
    VELOCIDADE_MAXIMA_KMH = os.getenv("VELOCIDADE_MAXIMA_KMH") or "80"
    # US08-T02: média por janela, ARITMETICA ou ESPACIAL (decisão do PO, docs/US08-T02.md).
    # Vazio = indefinido: a janela grava os dois candidatos e valor NULL.
    # Decisão do PO (2026-12-02): ESPACIAL (Σ distância ÷ Σ tempo).
    VELOCIDADE_MEDIA_METODO = os.getenv("VELOCIDADE_MEDIA_METODO") or "ESPACIAL"
