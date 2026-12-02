from flask import Blueprint, render_template
from flask_login import login_required, current_user

from app.models.ai_draft import AIDraft
from app.services.audit import get_effective_user_id
from app.services.clock import today as app_today
from app.services.tax import get_income_expense_summary

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    today = app_today()
    year = today.year
    month = today.month

    user_id = get_effective_user_id()
    monthly = get_income_expense_summary(user_id, year, month)
    yearly = get_income_expense_summary(user_id, year)

    # 月別推移（1月〜当月）
    monthly_trend = []
    for m in range(1, month + 1):
        s = get_income_expense_summary(user_id, year, m)
        monthly_trend.append({
            "month": m,
            "income": int(s["income"]),
            "expense": int(s["expense"]),
        })

    # 解析済みのまま放置されている AI 仕訳下書き（仕訳登録すると削除される）
    pending_draft_count = AIDraft.query.filter_by(
        user_id=user_id, status="analyzed"
    ).count()

    return render_template(
        "dashboard.html",
        year=year,
        month=month,
        monthly=monthly,
        yearly=yearly,
        monthly_trend=monthly_trend,
        pending_draft_count=pending_draft_count,
    )
