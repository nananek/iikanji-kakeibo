from datetime import datetime, timezone

from sqlalchemy.orm import validates

from app.extensions import db
from app.services.account_codes import normalize_account_code


class JournalEntry(db.Model):
    """仕訳伝票"""

    __tablename__ = "journal_entries"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    entry_number = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(255), nullable=False, default="")
    source = db.Column(db.String(20), nullable=False, default="journal")
    batch_id = db.Column(db.String(36), nullable=True, index=True)
    # クライアントが指定する再送用のキー (Idempotency-Key)。同じキーの再送は
    # 新しい仕訳を作らず既存の仕訳を返す (多重送信対策)。
    client_key = db.Column(db.String(128), nullable=True)
    fiscal_period = db.Column(db.Integer, nullable=True)  # 0=期首振戻, 1-12=通常月, 13-15=決算月1-3, 16=損益振替
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    lines = db.relationship(
        "JournalEntryLine",
        backref="journal_entry",
        lazy="select",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "entry_number", name="uq_user_entry_number"
        ),
        db.Index(
            "uq_journal_entries_user_client_key",
            "user_id", "client_key", unique=True,
        ),
    )

    @property
    def total_debit(self):
        return sum(line.debit_amount for line in self.lines)

    @property
    def total_credit(self):
        return sum(line.credit_amount for line in self.lines)

    @property
    def is_balanced(self):
        return self.total_debit == self.total_credit

    def __repr__(self):
        return f"<JournalEntry #{self.entry_number} {self.date}>"


class JournalEntryLine(db.Model):
    """仕訳明細行"""

    __tablename__ = "journal_entry_lines"

    id = db.Column(db.Integer, primary_key=True)
    journal_entry_id = db.Column(
        db.Integer, db.ForeignKey("journal_entries.id"), nullable=False
    )
    account_user_id = db.Column(db.Integer, nullable=False)
    account_code = db.Column(db.String(10), nullable=False)
    debit_amount = db.Column(db.Numeric(12, 0), nullable=False, default=0)
    credit_amount = db.Column(db.Numeric(12, 0), nullable=False, default=0)
    description = db.Column(db.String(255), default="")

    __table_args__ = (
        db.ForeignKeyConstraint(
            ["account_user_id", "account_code"],
            ["accounts.user_id", "accounts.code"],
            name="fk_jel_account",
        ),
    )

    @validates("account_code")
    def _normalize_account_code(self, key, value):
        return normalize_account_code(value)

    def __repr__(self):
        return f"<JournalEntryLine {self.account_code} D:{self.debit_amount} C:{self.credit_amount}>"
