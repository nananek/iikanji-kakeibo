"""再送を畳むための Idempotency-Key 列を追加

AI 解析の下書き (ai_drafts) と仕訳 (journal_entries) に、クライアントが
指定する再送用キー client_key を追加する。ユーザー単位で一意。
既存行は NULL のまま (キー未指定の従来クライアントは挙動不変)。

Revision ID: 053_client_request_idempotency
Revises: 052_mcp_oauth
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "053_client_request_idempotency"
down_revision = "052_mcp_oauth"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "ai_drafts",
        sa.Column("client_key", sa.String(128), nullable=True),
    )
    op.create_index(
        "uq_ai_drafts_user_client_key",
        "ai_drafts",
        ["user_id", "client_key"],
        unique=True,
    )
    op.add_column(
        "journal_entries",
        sa.Column("client_key", sa.String(128), nullable=True),
    )
    op.create_index(
        "uq_journal_entries_user_client_key",
        "journal_entries",
        ["user_id", "client_key"],
        unique=True,
    )


def downgrade():
    op.drop_index(
        "uq_journal_entries_user_client_key", table_name="journal_entries"
    )
    op.drop_column("journal_entries", "client_key")
    op.drop_index("uq_ai_drafts_user_client_key", table_name="ai_drafts")
    op.drop_column("ai_drafts", "client_key")
