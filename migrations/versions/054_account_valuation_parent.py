"""勘定科目に評価勘定 (引当金) の対象資産科目を持たせる列を追加

`accounts.parent_account_code` が非 NULL の科目は、指定した資産科目の
評価勘定 (引当金) として扱う。1 つの資産科目に複数ぶら下げられる。

Revision ID: 054_account_valuation_parent
Revises: 053_client_request_idempotency
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "054_account_valuation_parent"
down_revision = "053_client_request_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "accounts",
        sa.Column("parent_account_code", sa.String(10), nullable=True),
    )


def downgrade():
    op.drop_column("accounts", "parent_account_code")
