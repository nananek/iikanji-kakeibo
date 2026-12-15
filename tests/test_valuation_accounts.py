"""資産科目の評価勘定 (引当金) の設定・貸借対照表表示"""

import json
from datetime import date

from app.models.account import Account
from tests.conftest import make_journal


def _create(client, code, name, type_id, parent=None):
    payload = {"code": code, "name": name, "account_type_id": type_id}
    if parent is not None:
        payload["parent_account_code"] = parent
    return client.post(
        "/accounts/api/new",
        data=json.dumps(payload),
        content_type="application/json",
    )


def _update(client, code, **fields):
    payload = {"code": code, "name": "更新", "is_active": True}
    payload.update(fields)
    return client.post(
        f"/accounts/api/{code}",
        data=json.dumps(payload),
        content_type="application/json",
    )


def _add_valuation(db, user, account_types, code, name, parent_code):
    acct = Account(
        user_id=user.id,
        account_type_id=account_types["asset"].id,
        code=code,
        name=name,
        parent_account_code=parent_code,
        is_active=True,
        display_order=200,
    )
    db.session.add(acct)
    db.session.commit()
    return acct


class TestValuationAccountApi:
    def test_create_links_to_asset_parent(
        self, db, logged_in_client, user, accounts, account_types
    ):
        resp = _create(
            logged_in_client, "1070", "つみたてNISA引当金",
            account_types["asset"].id, parent="1020",
        )
        assert resp.status_code == 200
        acct = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert acct.parent_account_code == "1020"
        data = logged_in_client.get("/accounts/api/1070").get_json()
        assert data["parent_account_code"] == "1020"
        html = logged_in_client.get("/accounts/").get_data(as_text=True)
        assert "評価勘定: 普通預金" in html

    def test_multiple_valuations_on_one_parent(
        self, db, logged_in_client, user, accounts, account_types
    ):
        r1 = _create(logged_in_client, "1070", "引当1",
                     account_types["asset"].id, parent="1020")
        r2 = _create(logged_in_client, "1080", "引当2",
                     account_types["asset"].id, parent="1020")
        assert r1.status_code == 200 and r2.status_code == 200
        assert Account.query.filter_by(
            user_id=user.id, parent_account_code="1020"
        ).count() == 2

    def test_create_rejects_non_asset_parent(
        self, db, logged_in_client, accounts, account_types
    ):
        resp = _create(
            logged_in_client, "1070", "引当",
            account_types["asset"].id, parent="5010",
        )
        assert resp.status_code == 400
        assert "資産科目" in resp.get_json()["error"]

    def test_create_rejects_non_asset_valuation(
        self, db, logged_in_client, accounts, account_types
    ):
        resp = _create(
            logged_in_client, "5099", "費用引当",
            account_types["expense"].id, parent="1020",
        )
        assert resp.status_code == 400
        assert "資産科目" in resp.get_json()["error"]

    def test_create_rejects_missing_parent(
        self, db, logged_in_client, accounts, account_types
    ):
        resp = _create(
            logged_in_client, "1070", "引当",
            account_types["asset"].id, parent="9999",
        )
        assert resp.status_code == 400
        assert "見つかりません" in resp.get_json()["error"]

    def test_update_sets_and_clears_parent(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _create(logged_in_client, "1070", "引当",
                account_types["asset"].id)
        resp = _update(logged_in_client, "1070", parent_account_code="1020")
        assert resp.status_code == 200
        acct = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert acct.parent_account_code == "1020"

        # parent_account_code を送らない更新では既存リンクを保持する
        resp = logged_in_client.post(
            "/accounts/api/1070",
            data=json.dumps({"code": "1070", "name": "引当（改名）", "is_active": True}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        db.session.expire_all()
        acct = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert acct.parent_account_code == "1020"

        resp = _update(logged_in_client, "1070", parent_account_code="")
        assert resp.status_code == 200
        db.session.expire_all()
        acct = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert acct.parent_account_code is None

    def test_update_rejects_self_and_chained_parent(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _create(logged_in_client, "1070", "引当",
                account_types["asset"].id, parent="1020")
        resp = _update(logged_in_client, "1010", parent_account_code="1010")
        assert resp.status_code == 400
        assert "自分自身" in resp.get_json()["error"]

        # 評価勘定を別の評価勘定の親にはできない
        _create(logged_in_client, "1080", "引当2", account_types["asset"].id)
        resp = _update(logged_in_client, "1080", parent_account_code="1070")
        assert resp.status_code == 400
        assert "評価勘定" in resp.get_json()["error"]

    def test_parent_with_children_cannot_become_valuation(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _create(logged_in_client, "1070", "引当",
                account_types["asset"].id, parent="1020")
        resp = _update(logged_in_client, "1020", parent_account_code="1010")
        assert resp.status_code == 400
        assert "評価勘定がある科目" in resp.get_json()["error"]

    def test_rename_parent_follows_to_children(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _create(logged_in_client, "1070", "引当",
                account_types["asset"].id, parent="1020")
        resp = logged_in_client.post(
            "/accounts/api/1020",
            data=json.dumps({
                "code": "1021", "name": "普通預金", "is_active": True,
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200
        db.session.expire_all()
        child = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert child.parent_account_code == "1021"

    def test_type_change_blocked_when_linked(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _create(logged_in_client, "1070", "引当",
                account_types["asset"].id, parent="1020")
        # 子がある親を費用に変更
        resp = _update(
            logged_in_client, "1020",
            account_type_id=account_types["expense"].id,
        )
        assert resp.status_code == 400
        # 親がある子を費用に変更（リンクを残したまま）
        resp = _update(
            logged_in_client, "1070",
            account_type_id=account_types["expense"].id,
        )
        assert resp.status_code == 400
        # リンクを外せば変更できる
        resp = _update(
            logged_in_client, "1070",
            account_type_id=account_types["expense"].id,
            parent_account_code="",
        )
        assert resp.status_code == 200
        db.session.expire_all()
        acct = Account.query.filter_by(user_id=user.id, code="1070").first()
        assert acct.parent_account_code is None
        assert acct.account_type.code == "expense"


class TestValuationBalanceSheet:
    def _setup(self, db, user, account_types):
        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        _add_valuation(db, user, account_types, "1080", "別引当金", "1020")

    def test_net_and_nested_breakdown(
        self, db, logged_in_client, user, accounts, account_types
    ):
        self._setup(db, user, account_types)
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        make_journal(db, user.id, "5010", "1080", 10000,
                     entry_date=date(2026, 5, 3), source="cashbook")

        resp = logged_in_client.get("/reports/bs?year=2026")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        i_parent = html.index("普通預金")
        i_gross = html.index("本来の残高")
        i_v1 = html.index("つみたてNISA引当金")
        i_v2 = html.index("別引当金")
        assert i_parent < i_gross < i_v1 < i_v2
        # 実質残高 60,000 / 本来の残高 100,000 / 引当 -30,000, -10,000
        assert "&yen;60,000" in html
        assert "&yen;100,000" in html
        assert "-&yen;30,000" in html
        assert "-&yen;10,000" in html
        # 資産合計は純額、貸借は一致
        assert "資産合計:</strong> &yen;60,000" in html
        assert "text-bg-success" in html

    def test_parent_with_zero_balance_still_wraps_valuation(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        resp = logged_in_client.get("/reports/bs?year=2026")
        html = resp.get_data(as_text=True)
        assert "普通預金" in html
        assert "本来の残高" in html
        assert "つみたてNISA引当金" in html
        assert "-&yen;30,000" in html

    def test_zero_balance_valuation_is_not_nested(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        resp = logged_in_client.get("/reports/bs?year=2026")
        html = resp.get_data(as_text=True)
        assert "普通預金" in html
        assert "つみたてNISA引当金" not in html
        assert "本来の残高" not in html
        assert "&yen;100,000" in html

    def test_hidden_parent_does_not_leak_name(
        self, db, client, user, auditor, accounts, account_types
    ):
        """Lv2 で親が非公開・評価勘定だけ公開なら、親名を出さず単独行にする。"""
        from app.models.audit import AuditGrant, AuditGrantAccount

        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        grant = AuditGrant(
            owner_user_id=user.id, auditor_user_id=auditor.id,
            permission_level=2, status="active",
        )
        db.session.add(grant)
        db.session.flush()
        db.session.add(AuditGrantAccount(
            audit_grant_id=grant.id, account_user_id=user.id,
            account_code="1070",
        ))
        db.session.commit()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(auditor.id)
            sess["acting_as_user_id"] = user.id
            sess["acting_as_permission_level"] = 2
        resp = client.get("/reports/bs?year=2026")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "つみたてNISA引当金" in html
        assert "普通預金" not in html


class TestValuationTrialBalance:
    def _setup(self, db, user, account_types):
        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        _add_valuation(db, user, account_types, "1080", "別引当金", "1020")

    def test_trial_balance_nests_valuation_rows(
        self, db, logged_in_client, user, accounts, account_types
    ):
        self._setup(db, user, account_types)
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        make_journal(db, user.id, "5010", "1080", 10000,
                     entry_date=date(2026, 5, 3), source="cashbook")

        resp = logged_in_client.get("/reports/balance?year=2026&pf=0&pt=15")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        i_parent = html.index("普通預金")
        i_gross = html.index("本来の残高")
        i_v1 = html.index("つみたてNISA引当金")
        i_v2 = html.index("別引当金")
        assert i_parent < i_gross < i_v1 < i_v2
        # 親行は実質残高 60,000（借方 100,000 / 貸方 40,000）
        assert "&yen;60,000" in html
        assert "&yen;100,000" in html
        assert "-&yen;30,000" in html
        assert "-&yen;10,000" in html
        # 資産小計は実質残高の合計
        i_sub = html.index("資産 小計")
        assert "&yen;60,000" in html[i_sub:i_sub + 500]

    def test_zero_balance_parent_still_wraps_children(
        self, db, logged_in_client, user, accounts, account_types
    ):
        self._setup(db, user, account_types)
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        make_journal(db, user.id, "5010", "1080", 10000,
                     entry_date=date(2026, 5, 3), source="cashbook")
        resp = logged_in_client.get("/reports/balance?year=2026&pf=0&pt=15")
        html = resp.get_data(as_text=True)
        assert html.index("普通預金") < html.index("つみたてNISA引当金")
        assert "つみたてNISA引当金" in html
        # 親自身の動きが無いので「本来の残高」行は出さない
        assert "本来の残高" not in html
        assert "-&yen;30,000" in html

    def test_valuation_without_movements_is_not_nested(
        self, db, logged_in_client, user, accounts, account_types
    ):
        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        resp = logged_in_client.get("/reports/balance?year=2026&pf=0&pt=15")
        html = resp.get_data(as_text=True)
        assert "普通預金" in html
        assert "つみたてNISA引当金" not in html
        assert "本来の残高" not in html

    def test_hidden_parent_does_not_leak_name(
        self, db, client, user, auditor, accounts, account_types
    ):
        from app.models.audit import AuditGrant, AuditGrantAccount

        _add_valuation(db, user, account_types, "1070", "つみたてNISA引当金", "1020")
        make_journal(db, user.id, "1020", "4010", 100000,
                     entry_date=date(2026, 5, 1), source="cashbook")
        make_journal(db, user.id, "5010", "1070", 30000,
                     entry_date=date(2026, 5, 2), source="cashbook")
        grant = AuditGrant(
            owner_user_id=user.id, auditor_user_id=auditor.id,
            permission_level=2, status="active",
        )
        db.session.add(grant)
        db.session.flush()
        db.session.add(AuditGrantAccount(
            audit_grant_id=grant.id, account_user_id=user.id,
            account_code="1070",
        ))
        db.session.commit()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(auditor.id)
            sess["acting_as_user_id"] = user.id
            sess["acting_as_permission_level"] = 2
        resp = client.get("/reports/balance?year=2026&pf=0&pt=15")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "つみたてNISA引当金" in html
        assert "普通預金" not in html
