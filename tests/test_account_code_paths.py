"""勘定科目コード正規化がすべての入力経路に効いていることのテスト"""

import json
from datetime import date

import pytest

from app.extensions import db
from app.forms.cashbook import CashbookForm
from app.forms.medical import MedicalExpenseForm
from app.models.account import Account
from app.models.journal import JournalEntry, JournalEntryLine
from app.services.account_codes import normalize_account_code
from app.services.clock import today as app_today
from app.services.import_ops import import_rows


class TestNormalizeFunction:
    @pytest.mark.parametrize("raw,expected", [
        ("00A-1.B", "a-1.b"),
        (" 0010 ", "10"),
        ("000", "0"),
        ("", ""),
        (None, ""),
        ("Ab.C-D9", "ab.c-d9"),
    ])
    def test_normalize(self, raw, expected):
        assert normalize_account_code(raw) == expected


class TestAccountApiPaths:
    def test_get_and_balance_normalize_path(
        self, db, logged_in_client, user, accounts, account_types
    ):
        resp = logged_in_client.post(
            "/accounts/api/new",
            data=json.dumps({
                "code": "00A-1.B", "name": "テスト資産",
                "account_type_id": account_types["asset"].id,
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200

        resp = logged_in_client.get("/accounts/api/00A-1.B")
        assert resp.status_code == 200
        assert resp.get_json()["code"] == "a-1.b"

        resp = logged_in_client.get("/accounts/api/00A-1.B/balance")
        assert resp.status_code == 200

    def test_update_normalizes_path_and_parent(
        self, db, logged_in_client, user, accounts, account_types
    ):
        parent = Account(
            user_id=user.id, account_type_id=account_types["asset"].id,
            code="a-1.b", name="親", is_active=True,
        )
        child = Account(
            user_id=user.id, account_type_id=account_types["asset"].id,
            code="c-2.d", name="子", is_active=True,
        )
        db.session.add_all([parent, child])
        db.session.commit()

        resp = logged_in_client.post(
            "/accounts/api/00C-2.D",
            data=json.dumps({
                "name": "子", "code": "C-2.D", "is_active": True,
                "account_type_id": account_types["asset"].id,
                "parent_account_code": "00A-1.B",
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200
        db.session.expire_all()
        assert Account.query.filter_by(user_id=user.id, code="c-2.d").first() is not None
        assert Account.query.filter_by(user_id=user.id, code="c-2.d").first().parent_account_code == "a-1.b"


class TestJournalPaths:
    def test_rest_api_create_journal_normalizes_codes(
        self, db, client, user, accounts, auth_header
    ):
        resp = client.post("/api/v1/journals", headers=auth_header, json={
            "date": app_today().isoformat(),
            "description": "正規化テスト",
            "lines": [
                {"account_code": "05010", "debit": 1200},
                {"account_code": "01010", "credit": 1200},
            ],
        })
        assert resp.status_code == 201, resp.get_json()
        entry = JournalEntry.query.filter_by(user_id=user.id).first()
        codes = {l.account_code for l in entry.lines}
        assert codes == {"5010", "1010"}

    def test_web_journal_create_api_normalizes_codes(
        self, db, logged_in_client, user, accounts
    ):
        resp = logged_in_client.post(
            "/journal/create-api",
            data=json.dumps({
                "date": app_today().isoformat(),
                "description": "Web正規化",
                "lines": [
                    {"account_code": "05010", "debit_amount": 800, "credit_amount": 0},
                    {"account_code": "01010", "debit_amount": 0, "credit_amount": 800},
                ],
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.get_json()
        entry = JournalEntry.query.filter_by(user_id=user.id).first()
        codes = {l.account_code for l in entry.lines}
        assert codes == {"5010", "1010"}

    def test_ai_suggestion_parser_normalizes_codes(self, db, user, accounts):
        from app.services.ai_receipt import _parse_suggestions_list
        suggestions = _parse_suggestions_list(user.id, [{
            "title": "案", "date": app_today().isoformat(),
            "entry_description": "テスト",
            "lines": [
                {"account_code": "005010", "debit_amount": 500, "credit_amount": 0},
                {"account_code": "001010", "debit_amount": 0, "credit_amount": 500},
            ],
        }])
        assert len(suggestions) == 1
        codes = {l["account_code"] for l in suggestions[0].lines}
        assert codes == {"5010", "1010"}


class TestFormPaths:
    def test_cashbook_form_filters_normalize(self, app):
        with app.test_request_context():
            form = CashbookForm(data={
                "payment_account_code": "01010",
                "category_account_code": "05010",
            })
            assert form.payment_account_code.data == "1010"
            assert form.category_account_code.data == "5010"

    def test_medical_form_filters_normalize(self, app):
        with app.test_request_context():
            form = MedicalExpenseForm(data={"payment_account_code": "01010"})
            assert form.payment_account_code.data == "1010"

    def test_cashbook_post_normalizes_codes(
        self, db, logged_in_client, user, accounts
    ):
        resp = logged_in_client.post("/cashbook/new", data={
            "date": app_today().isoformat(),
            "transaction_type": "expense",
            "payment_account_code": "01010",
            "category_account_code": "05010",
            "amount": "1500",
            "description": "ランチ",
            "fiscal_period": "",
        })
        assert resp.status_code in (302, 303)
        entry = JournalEntry.query.filter_by(user_id=user.id).first()
        codes = {l.account_code for l in entry.lines}
        assert codes == {"1010", "5010"}

    def test_import_rows_normalizes_codes(self, db, user, accounts):
        result = import_rows(user.id, "01010", [{
            "enabled": True,
            "date": app_today().isoformat(),
            "description": "取込",
            "deposit": 0,
            "withdrawal": 900,
            "category_code": "05010",
        }], source="csv")
        assert result["imported"] == 1
        entry = JournalEntry.query.filter_by(user_id=user.id).first()
        codes = {l.account_code for l in entry.lines}
        assert codes == {"1010", "5010"}

    def test_api_import_csv_rows_normalizes_payment_code(self, db, user, accounts):
        from app.services.api_ops import import_csv_rows
        result = import_csv_rows(user.id, "01010", [{
            "enabled": True,
            "date": app_today().isoformat(),
            "description": "API取込",
            "deposit": 0,
            "withdrawal": 700,
            "category_code": "05010",
        }], source="csv")
        assert result["imported"] == 1
        entry = JournalEntry.query.filter_by(user_id=user.id).first()
        codes = {l.account_code for l in entry.lines}
        assert codes == {"1010", "5010"}


class TestAccountCodeRenameCascade:
    def test_rename_updates_all_references(
        self, db, logged_in_client, user, accounts, account_types
    ):
        from app.models.audit import AuditGrant, AuditGrantAccount
        from app.models.balance_cache import BalanceCache
        from app.models.csv_column_profile import CsvColumnProfile
        from app.models.tax_form import TaxFormField, TaxFormMapping
        from app.models.user import User
        from tests.conftest import make_journal

        acct = Account(
            user_id=user.id, account_type_id=account_types["asset"].id,
            code="11020", name="つみたてNISA", is_active=True, is_system=False,
        )
        child = Account(
            user_id=user.id, account_type_id=account_types["asset"].id,
            code="11030", name="子", is_active=True, is_system=False,
            parent_account_code="11020",
        )
        auditor = User(
            username="auditor2", email="auditor2@example.com", user_type="auditor",
        )
        auditor.set_password("password123")
        field = TaxFormField(
            form_type="general", page=4, section="bs_assets", row_code="1",
            name="資産の部", account_type_code="asset",
        )
        db.session.add_all([acct, child, auditor, field])
        db.session.commit()

        make_journal(db, user.id, "11020", "1010", 1000)
        db.session.add(TaxFormMapping(
            user_id=user.id, account_code="11020", field_id=field.id,
        ))
        grant = AuditGrant(
            owner_user_id=user.id, auditor_user_id=auditor.id, permission_level=2,
        )
        db.session.add(grant)
        db.session.flush()
        db.session.add(AuditGrantAccount(
            audit_grant_id=grant.id, account_user_id=user.id,
            account_code="11020",
        ))
        db.session.add(BalanceCache(
            user_id=user.id, account_code="11020", year=2026, period=1,
            cumulative_debit=0, cumulative_credit=0,
        ))
        db.session.add(CsvColumnProfile(
            user_id=user.id, account_code="11020", date_col=0, desc_col=1,
        ))
        db.session.commit()

        resp = logged_in_client.post(
            "/accounts/api/11020",
            data=json.dumps({
                "name": "つみたてNISA", "code": "1020.nisa", "is_active": True,
                "account_type_id": account_types["asset"].id,
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)

        db.session.expire_all()
        assert Account.query.filter_by(user_id=user.id, code="11020").first() is None
        assert Account.query.filter_by(user_id=user.id, code="1020.nisa").first() is not None
        assert Account.query.filter_by(user_id=user.id, code="11030").first().parent_account_code == "1020.nisa"
        assert JournalEntryLine.query.filter_by(
            account_user_id=user.id, account_code="1020.nisa"
        ).count() == 1
        assert TaxFormMapping.query.filter_by(
            user_id=user.id, account_code="1020.nisa"
        ).count() == 1
        assert AuditGrantAccount.query.filter_by(
            account_user_id=user.id, account_code="1020.nisa"
        ).count() == 1
        assert BalanceCache.query.filter_by(
            user_id=user.id, account_code="1020.nisa"
        ).count() == 1
        assert CsvColumnProfile.query.filter_by(
            user_id=user.id, account_code="1020.nisa"
        ).count() == 1


class TestLedgerPath:
    def test_ledger_query_normalizes_account_code(self, db, logged_in_client, user, accounts):
        resp = logged_in_client.get("/reports/ledger?account_code=01010")
        assert resp.status_code == 200
