import re
from datetime import date

from app.services.clock import today as app_today

from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required, current_user
from sqlalchemy import func

from app.extensions import db
from app.models.account import Account, AccountType
from app.models.audit import AuditGrantAccount
from app.models.balance_cache import BalanceCache
from app.models.csv_column_profile import CsvColumnProfile
from app.models.journal import JournalEntryLine
from app.models.tax_form import TaxFormMapping
from app.services.account_codes import (
    ACCOUNT_CODE_RE as _ACCOUNT_CODE_RE,
    normalize_account_code as _normalize_account_code,
)
from app.services.accounting import create_transfer_entry
from app.services.audit import get_effective_user_id, get_allowed_account_codes


def _get_account_balance(account):
    """科目の全期間残高を計算"""
    result = db.session.query(
        func.coalesce(func.sum(JournalEntryLine.debit_amount), 0),
        func.coalesce(func.sum(JournalEntryLine.credit_amount), 0),
    ).filter(
        JournalEntryLine.account_user_id == account.user_id,
        JournalEntryLine.account_code == account.code,
    ).first()
    d, c = int(result[0]), int(result[1])
    if account.account_type.normal_balance == "debit":
        return d - c
    return c - d


def _validate_valuation_parent(user_id, parent_code, type_code, own_code=None):
    """評価勘定の対象資産科目を検証して Account を返す。空なら None。"""
    if not parent_code:
        return None
    if type_code != "asset":
        raise ValueError("評価勘定は資産科目にのみ設定できます。")
    parent = Account.query.filter_by(user_id=user_id, code=parent_code).first()
    if not parent:
        raise ValueError("評価勘定の対象科目が見つかりません。")
    if own_code and parent.code == own_code:
        raise ValueError("自分自身を評価勘定の対象にはできません。")
    if parent.account_type.code != "asset":
        raise ValueError("評価勘定の対象は資産科目にしてください。")
    if parent.parent_account_code:
        raise ValueError("評価勘定の科目を対象にはできません。")
    return parent


def _next_code(code: str, user_id: int) -> str:
    """科目コードの末尾番号をインクリメントして未使用のコードを返す"""
    match = re.match(r"^(.*?)(\d+)$", code)
    if not match:
        return code + "2"
    prefix, num_str = match.group(1), match.group(2)
    width = len(num_str)
    next_num = int(num_str) + 1
    while True:
        candidate = f"{prefix}{next_num:0{width}d}"
        exists = Account.query.filter_by(user_id=user_id, code=candidate).first()
        if not exists:
            return candidate
        next_num += 1

bp = Blueprint("accounts", __name__, url_prefix="/accounts")


TAX_CATEGORIES = [
    ("", "なし"),
    ("social_insurance", "社会保険料控除"),
    ("life_insurance", "生命保険料控除"),
    ("earthquake_insurance", "地震保険料控除"),
    ("medical", "医療費控除"),
    ("donation", "寄附金控除"),
    ("ideco", "小規模企業共済等掛金控除"),
    ("withholding_tax", "源泉所得税"),
    ("resident_tax", "住民税"),
]

COST_TYPES = [
    ("occasional", "随時費"),
    ("fixed", "固定費"),
    ("variable", "変動費"),
]


@bp.route("/")
@login_required
def index():
    account_types = AccountType.query.order_by(AccountType.display_order).all()
    accounts = (
        Account.query
        .filter_by(user_id=get_effective_user_id())
        .order_by(Account.code)
        .all()
    )

    # Lv2: 公開科目のみ
    allowed_codes = get_allowed_account_codes()
    if allowed_codes is not None:
        accounts = [a for a in accounts if a.code in allowed_codes]

    grouped = {}
    for at in account_types:
        grouped[at] = [a for a in accounts if a.account_type_id == at.id]

    expense_type = AccountType.query.filter_by(code="expense").first()
    revenue_type = AccountType.query.filter_by(code="revenue").first()
    asset_type = AccountType.query.filter_by(code="asset").first()

    tax_category_labels = {k: v for k, v in TAX_CATEGORIES if k}

    # Alpine accountEditor 用: 科目区分ごとの有効科目リスト
    accounts_by_type = {
        at.id: [
            {
                "code": a.code,
                "name": a.name,
                "parent_account_code": a.parent_account_code or "",
            }
            for a in grouped[at] if a.is_active
        ]
        for at in account_types
    }

    by_code = {a.code: a for a in accounts}
    parent_names = {
        a.code: by_code[a.parent_account_code].name
        for a in accounts
        if a.parent_account_code and a.parent_account_code in by_code
    }

    return render_template(
        "accounts/index.html",
        grouped=grouped,
        account_types=account_types,
        expense_type_id=expense_type.id if expense_type else 0,
        revenue_type_id=revenue_type.id if revenue_type else 0,
        asset_type_id=asset_type.id if asset_type else 0,
        tax_categories=TAX_CATEGORIES,
        tax_category_labels=tax_category_labels,
        cost_types=COST_TYPES,
        accounts_by_type=accounts_by_type,
        parent_names=parent_names,
    )


@bp.route("/api/<account_code>")
@login_required
def api_get(account_code):
    """編集・コピー用: アカウントデータをJSONで返す"""
    account_code = _normalize_account_code(account_code)
    account = Account.query.filter_by(
        user_id=get_effective_user_id(), code=account_code
    ).first_or_404()

    copy = request.args.get("copy") == "1"
    if copy and account.system_role:
        return jsonify({"error": "この科目はコピーできません。"}), 400
    data = {
        "code": account.code,
        "name": account.name,
        "account_type_id": account.account_type_id,
        "description": account.description or "",
        "tax_category": account.tax_category or "",
        "cost_type": account.cost_type or "",
        "is_active": account.is_active,
        "is_system": account.is_system,
        "system_role": account.system_role or "",
        "parent_account_code": account.parent_account_code or "",
    }
    if copy:
        data["code"] = _next_code(account.code, get_effective_user_id())
        data["is_system"] = False
        data["system_role"] = ""

    return jsonify(data)


@bp.route("/api/<account_code>/balance")
@login_required
def api_balance(account_code):
    """科目の残高を返す"""
    account_code = _normalize_account_code(account_code)
    account = Account.query.filter_by(
        user_id=get_effective_user_id(), code=account_code
    ).first_or_404()
    balance = _get_account_balance(account)
    return jsonify({"balance": balance})


@bp.route("/api/new", methods=["POST"])
@login_required
def api_create():
    """新規作成API"""
    data = request.get_json()
    code = _normalize_account_code(data.get("code"))
    name = (data.get("name") or "").strip()
    account_type_id = data.get("account_type_id")

    if not code:
        return jsonify({"error": "科目コードは必須です。"}), 400
    if len(code) > 10:
        return jsonify({"error": "科目コードは10文字以内にしてください。"}), 400
    if not _ACCOUNT_CODE_RE.match(code):
        return jsonify({
            "error": "科目コードは英小文字・数字・-・. で指定してください。"
        }), 400
    if not name:
        return jsonify({"error": "科目名は必須です。"}), 400
    if len(name) > 100:
        return jsonify({"error": "科目名は100文字以内にしてください。"}), 400
    if not account_type_id:
        return jsonify({"error": "科目区分は必須です。"}), 400

    existing = Account.query.filter_by(
        user_id=get_effective_user_id(), code=code
    ).first()
    if existing:
        return jsonify({"error": "この科目コードは既に使われています。"}), 400

    account_type = db.session.get(AccountType, int(account_type_id))
    if account_type is None:
        return jsonify({"error": "科目区分が不正です。"}), 400

    parent_code = _normalize_account_code(data.get("parent_account_code"))
    try:
        parent = _validate_valuation_parent(
            get_effective_user_id(), parent_code, account_type.code
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    account = Account(
        user_id=get_effective_user_id(),
        account_type_id=account_type.id,
        code=code,
        name=name,
        description=(data.get("description") or "").strip(),
        tax_category=data.get("tax_category") or None,
        cost_type=data.get("cost_type") or None,
        parent_account_code=parent.code if parent else None,
        is_system=False,
        is_active=data.get("is_active", True),
        display_order=0,
    )
    db.session.add(account)
    db.session.commit()

    return jsonify({"success": True, "message": f"勘定科目「{account.name}」を追加しました。"})


@bp.route("/api/<account_code>", methods=["POST"])
@login_required
def api_update(account_code):
    """更新API"""
    account_code = _normalize_account_code(account_code)
    account = Account.query.filter_by(
        user_id=get_effective_user_id(), code=account_code
    ).first_or_404()

    data = request.get_json()
    name = (data.get("name") or "").strip()

    if not name:
        return jsonify({"error": "科目名は必須です。"}), 400
    if len(name) > 100:
        return jsonify({"error": "科目名は100文字以内にしてください。"}), 400

    account.name = name
    account.description = (data.get("description") or "").strip()
    account.tax_category = data.get("tax_category") or None
    account.cost_type = data.get("cost_type") or None

    user_id = get_effective_user_id()
    new_is_active = data.get("is_active", True)

    # 評価勘定 (引当金) の紐づけと科目区分の整合性を先に検証する。
    type_id = account.account_type_id
    if not account.is_system and data.get("account_type_id"):
        type_id = int(data["account_type_id"])
    account_type = db.session.get(AccountType, type_id)
    if account_type is None:
        return jsonify({"error": "科目区分が不正です。"}), 400
    type_code = account_type.code

    children = Account.query.filter_by(
        user_id=user_id, parent_account_code=account.code
    ).all()
    if type_code != "asset" and children:
        return jsonify({
            "error": "評価勘定がある科目は資産科目にのみできます。"
        }), 400

    if "parent_account_code" in data:
        new_parent_code = _normalize_account_code(data.get("parent_account_code"))
    else:
        new_parent_code = account.parent_account_code or ""
    if new_parent_code:
        if children:
            return jsonify({
                "error": "評価勘定がある科目は評価勘定にできません。"
            }), 400
        try:
            parent = _validate_valuation_parent(
                user_id, new_parent_code, type_code, own_code=account.code
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    else:
        parent = None
    account.parent_account_code = parent.code if parent else None

    # 事業主勘定は無効化不可
    if account.system_role and not new_is_active:
        return jsonify({"error": "この科目はシステムで使用されるため無効化できません。"}), 400

    # 有効→無効 の場合: 残高振替チェック
    if account.is_active and not new_is_active:
        balance = _get_account_balance(account)
        if balance != 0:
            transfer_to_code = _normalize_account_code(
                data.get("transfer_to_account_code")
            )
            if not transfer_to_code:
                return jsonify({"error": "残高がある科目を無効化するには振替先を指定してください。",
                                "needs_transfer": True, "balance": balance}), 400
            transfer_to = Account.query.filter_by(
                user_id=get_effective_user_id(), code=transfer_to_code
            ).first()
            if not transfer_to or not transfer_to.is_active:
                return jsonify({"error": "振替先の科目が無効です。"}), 400

            # 残高を振替
            if balance > 0:
                if account.account_type.normal_balance == "debit":
                    from_code, to_code = account.code, transfer_to.code
                else:
                    from_code, to_code = transfer_to.code, account.code
                create_transfer_entry(
                    user_id=get_effective_user_id(),
                    date=app_today(),
                    from_account_code=from_code,
                    to_account_code=to_code,
                    amount=abs(balance),
                    description=f"科目無効化振替: {account.name} → {transfer_to.name}",
                )
            else:
                if account.account_type.normal_balance == "debit":
                    from_code, to_code = transfer_to.code, account.code
                else:
                    from_code, to_code = account.code, transfer_to.code
                create_transfer_entry(
                    user_id=get_effective_user_id(),
                    date=app_today(),
                    from_account_code=from_code,
                    to_account_code=to_code,
                    amount=abs(balance),
                    description=f"科目無効化振替: {account.name} → {transfer_to.name}",
                )
        account.deactivated_year = app_today().year

    # 無効→有効 の場合: deactivated_year クリア
    if not account.is_active and new_is_active:
        account.deactivated_year = None

    account.is_active = new_is_active

    if not account.is_system:
        code = _normalize_account_code(data.get("code"))
        if not code:
            return jsonify({"error": "科目コードは必須です。"}), 400
        if len(code) > 10:
            return jsonify({"error": "科目コードは10文字以内にしてください。"}), 400
        if not _ACCOUNT_CODE_RE.match(code):
            return jsonify({
                "error": "科目コードは英小文字・数字・-・. で指定してください。"
            }), 400

        existing = Account.query.filter_by(
            user_id=user_id, code=code
        ).filter(Account.code != account_code).first()
        if existing:
            return jsonify({"error": "この科目コードは既に使われています。"}), 400

        old_code = account.code
        if account_type is not None and data.get("account_type_id"):
            account.account_type_id = type_id
        if code != old_code:
            # 科目コードを参照している全テーブルを付け替える。
            # 既存の主キーを UPDATE すると FK 制約 (deferrable でない) に
            # 引っかかるため、新しいコードの科目行を先に INSERT し、
            # 参照側を移してから旧行を DELETE する。
            new_account = Account(
                user_id=user_id,
                code=code,
                account_type_id=account.account_type_id,
                name=account.name,
                description=account.description,
                tax_category=account.tax_category,
                cost_type=account.cost_type,
                system_role=account.system_role,
                parent_account_code=account.parent_account_code,
                is_system=account.is_system,
                is_active=account.is_active,
                deactivated_year=account.deactivated_year,
                display_order=account.display_order,
            )
            db.session.add(new_account)
            db.session.flush()

            JournalEntryLine.query.filter_by(
                account_user_id=user_id, account_code=old_code
            ).update({"account_code": code}, synchronize_session=False)
            TaxFormMapping.query.filter_by(
                user_id=user_id, account_code=old_code
            ).update({"account_code": code}, synchronize_session=False)
            AuditGrantAccount.query.filter_by(
                account_user_id=user_id, account_code=old_code
            ).update({"account_code": code}, synchronize_session=False)
            BalanceCache.query.filter_by(
                user_id=user_id, account_code=old_code
            ).update({"account_code": code}, synchronize_session=False)
            CsvColumnProfile.query.filter_by(
                user_id=user_id, account_code=old_code
            ).update({"account_code": code}, synchronize_session=False)
            # この科目を対象にしている評価勘定のリンクも追従させる。
            Account.query.filter_by(
                user_id=user_id, parent_account_code=old_code
            ).update({"parent_account_code": code}, synchronize_session=False)
            db.session.delete(account)
            db.session.flush()

    db.session.commit()

    return jsonify({"success": True, "message": f"勘定科目「{account.name}」を更新しました。"})
