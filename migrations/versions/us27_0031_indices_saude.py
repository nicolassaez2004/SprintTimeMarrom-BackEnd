"""US27/US30 (revisão): índices de cobertura das consultas mensais de GET /saude.

Medição com 50 usuários (docs/desempenho/US27-review-antes.json): a leitura de
``execucoes_coleta`` do painel de saúde levou 1,7 s em média e examinou 123,7 milhões
de linhas em 147 execuções (varredura completa: o índice de ``iniciada_em`` não cobre
``fonte``, ``estado`` e as demais colunas). As consultas agregadas da revisão filtram
por fonte + intervalo de ``iniciada_em`` e leem só estas colunas; em
``verificacoes_saude``, a busca de minutos com falha precisa de ``estado``. Com os dois
índices, as consultas são respondidas pelo índice (EXPLAIN ANALYZE em docs/desempenho/US27.md).
Não altera dados. No MySQL 8 o CREATE INDEX é online (INPLACE).

Revision ID: us27_0031
Revises: us27_0030
"""
from alembic import op

revision = "us27_0031"
down_revision = "us27_0030"
branch_labels = None
depends_on = None

COLETA = ("ix_execucoes_coleta_saude", "execucoes_coleta",
          ["fonte", "iniciada_em", "estado", "prevista_em", "recebidos", "lacuna_id"])
SONDAGENS = ("ix_verificacao_saude_componente_instante_estado", "verificacoes_saude",
             ["componente", "verificada_em", "estado"])


def upgrade():
    for nome, tabela, colunas in (COLETA, SONDAGENS):
        op.create_index(nome, tabela, colunas)


def downgrade():
    for nome, tabela, _ in (COLETA, SONDAGENS):
        op.drop_index(nome, table_name=tabela)
