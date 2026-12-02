import os
import secrets

from flask import Flask, g, request

from app.config import Config
from app.extensions import db, migrate, login_manager, csrf, limiter


# SECRET_KEY に設定されていたら本番起動を拒否する既知の安全でない値。
_INSECURE_SECRET_KEYS = {
    "",
    "dev-secret-key",
    "change-me-to-a-random-secret-key",
    "changeme",
    "secret",
    "changethis",
}


def _is_insecure_secret(secret) -> bool:
    if not isinstance(secret, str):
        return True
    if secret in _INSECURE_SECRET_KEYS:
        return True
    if secret.startswith("change-me"):
        return True
    # 短すぎる鍵 (総当たり可能) も本番では拒否する
    return len(secret) < 16


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # セッション Cookie の Secure 属性を決定する。
    # 1. 環境変数 SESSION_COOKIE_SECURE が明示されていればそれに従う
    # 2. そうでなければ PREFERRED_URL_SCHEME が https のときだけ有効化
    env_secure = os.environ.get("SESSION_COOKIE_SECURE")
    if env_secure is not None:
        cookie_secure = env_secure.strip().lower() in ("1", "true", "yes", "on")
    else:
        cookie_secure = str(
            app.config.get("PREFERRED_URL_SCHEME", "http")
        ).lower() == "https"
    app.config["SESSION_COOKIE_SECURE"] = cookie_secure
    app.config["REMEMBER_COOKIE_SECURE"] = cookie_secure

    # SECRET_KEY が既定値/空/短すぎるまま本番起動しないよう fail-fast する。
    # そのまま起動するとセッション・CSRF・remember-me トークンが偽造可能。
    # テスト (TESTING) と debug は対象外。
    if not app.debug and not app.config.get("TESTING"):
        if _is_insecure_secret(app.config.get("SECRET_KEY")):
            raise RuntimeError(
                "SECRET_KEY が未設定・既定値・または短すぎます。環境変数 "
                "SECRET_KEY に十分な長さのランダム値を設定してください。"
            )
        # SERVER_NAME 未設定だと url_for(_external=True) がリクエストの
        # Host ヘッダを使うため、Host 偽装で外部 URL (OAuth 検証 URI・
        # メール本文の URL 等) が汚染されうる。公開運用では必須。
        if not app.config.get("SERVER_NAME"):
            app.logger.warning(
                "SERVER_NAME が未設定です。Host ヘッダ偽装による外部 URL の "
                "汚染を防ぐため、公開運用では SERVER_NAME を設定してください。"
            )

    # Extensions
    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)

    # Models (import so Alembic can detect them)
    from app import models  # noqa: F401

    # Blueprints
    from app.views import register_blueprints
    register_blueprints(app)

    # JSON API は CSRF 免除
    from app.views.webauthn import bp as webauthn_bp
    csrf.exempt(webauthn_bp)
    from app.views.api import bp as api_bp
    csrf.exempt(api_bp)
    # MCP (Streamable HTTP) は Bearer トークンで認証するため CSRF 免除
    from app.views.mcp import bp as mcp_bp
    csrf.exempt(mcp_bp)
    # OAuth Device Flow のクライアント向けエンドポイントは CSRF 免除
    # (ブラウザ向けの authorize エンドポイントは CSRF 保護を維持)
    from app.views.oauth import device_authorization, token as oauth_token_view
    csrf.exempt(device_authorization)
    csrf.exempt(oauth_token_view)
    # MCP 向け動的クライアント登録・トークン失効もマシン向けで CSRF 免除
    from app.views.oauth import register as oauth_register_view
    from app.views.oauth import revoke as oauth_revoke_view
    csrf.exempt(oauth_register_view)
    csrf.exempt(oauth_revoke_view)

    # Before-request hook: CSP nonce を払い出す (インライン script 用)。
    @app.before_request
    def csp_nonce():
        g.csp_nonce = secrets.token_urlsafe(16)

    # Before-request hook for terms acceptance check
    @app.before_request
    def terms_acceptance_check():
        """規約改訂時の再同意フロー (Phase 1 #66)。

        `User.accepted_terms_version` が `CURRENT_TERMS_VERSION` と一致しない
        認証済みユーザーを `/auth/accept-terms` に強制リダイレクトする。
        `CURRENT_TERMS_VERSION` が空文字なら同意管理は無効化 (テスト・
        セルフホスト用)。
        """
        from flask import request, redirect, url_for
        from flask_login import current_user as cu
        if not cu.is_authenticated:
            return
        current_version = app.config.get("CURRENT_TERMS_VERSION", "")
        if not current_version:
            return
        if cu.accepted_terms_version == current_version:
            return
        endpoint = request.endpoint or ""
        # 同意画面自体・ログアウト・法的文書閲覧・静的アセット・
        # WebAuthn API は例外 (下の startswith 群で許可)。
        allowed = (
            "auth.accept_terms",
            "auth.logout",
        )
        if endpoint in allowed:
            return
        if (
            endpoint.startswith("static")
            or endpoint.startswith("legal.")
            or endpoint.startswith("webauthn.")
            or endpoint.startswith("api.")
            # OAuth デバイス認可フロー (TUI / MCP 等クライアント連携) は
            # 未同意でもブロックしない。クライアント側で「規約未同意のため
            # Web で同意が必要」と案内するのは難しいので、サーバー側で
            # オープンにしておく。Web UI 経由のアクセス時に同意フローへ
            # 誘導される設計。
            or endpoint.startswith("oauth.")
        ):
            return
        # 元々アクセスしようとしていたパスに戻れるよう ?next= を引き継ぐ
        return redirect(url_for("auth.accept_terms", next=request.path))

    # Before-request hook for audit permission control
    @app.before_request
    def audit_permission_check():
        from flask import request, redirect, url_for, session
        from flask_login import current_user as cu
        if not cu.is_authenticated:
            return
        from app.services.audit import (
            get_permission_level, is_acting_as_auditor, require_permission,
        )
        perm = get_permission_level()
        if perm is None:
            return
        endpoint = request.endpoint or ""
        # Static files, auth, external API, legal pages (contact 含む) は
        # 顧問権限制御の対象外 (公開ページ・お問い合わせは権限レベル問わず可)
        if (
            endpoint.startswith("static")
            or endpoint.startswith("auth.")
            or endpoint.startswith("api.")
            or endpoint.startswith("legal.")
            # OAuth 同意/デバイス接続フローは顧問権限の対象外
            # (クライアント連携はアカウント本人の操作)
            or endpoint.startswith("oauth.")
            or endpoint.startswith("mcp.")
        ):
            return
        # Auditor exit: always allow
        if endpoint == "auditor.exit_acting":
            return
        # セッションに保存された権限レベルは切替時の値なので、グラントが
        # 後から変更されていれば現在値に合わせる。Lv3 → Lv2 の降格後も
        # 古い Lv3 セッションで書き込みできてしまうのを防ぐ。
        owner_id = session.get("acting_as_user_id")
        if owner_id:
            from app.models.audit import AuditGrant
            grant = AuditGrant.query.filter_by(
                owner_user_id=owner_id, auditor_user_id=cu.id
            ).first()
            if grant is not None:
                session["acting_as_permission_level"] = grant.permission_level
                perm = grant.permission_level
        # 有償ゲート: 代理閲覧中、auditor 側または顧問先 owner 側のいずれかで
        # 顧問枠エンタイトルメントが必要。両者とも未契約 (= billing 側で枠が
        # 失効した) なら代理閲覧を即時終了させて auditor 自身のダッシュボードへ。
        # セルフホストモードでは UnlimitedBillingClient が常に True を返す。
        from app.services.entitlement import has_entitlement
        owner_id = session.get("acting_as_user_id")
        if owner_id:
            from app.models.user import User
            owner = db.session.get(User, owner_id)
            if owner is None or not (
                has_entitlement(cu, "audit_seat")
                or has_entitlement(owner, "audit_seat")
            ):
                # 既存パターン (services/audit.py / views/auditor.py:exit_acting)
                # と揃えて両セッションキーをクリアする。
                session.pop("acting_as_user_id", None)
                session.pop("acting_as_permission_level", None)
                from flask import flash
                flash(
                    "顧問枠の有効期限が切れています。顧問先または顧問の"
                    "プラン状況をご確認ください。",
                    "warning",
                )
                return redirect(url_for("auditor.dashboard"))
        # Lv1: only tax report
        if perm == 1:
            if endpoint not in ("reports.tax", "reports.medical_csv"):
                return redirect(url_for("reports.tax"))
        # Lv2: block import/AI/account changes/fiscal settings
        elif perm == 2:
            blocked_prefixes = (
                "csv_import.", "web_import.", "ofx_import.", "ai_journal.",
                "settings.fiscal", "settings.fiscal_close", "settings.fiscal_reopen",
            )
            if endpoint in blocked_prefixes or any(endpoint.startswith(p) for p in blocked_prefixes):
                from flask import flash
                flash("この権限レベルではこの機能を使用できません。", "warning")
                return redirect(url_for("dashboard.index"))
            # accounts: block modification (JSON API の新規作成・更新)
            # (旧名 new/edit/toggle/delete/api_add は実在しないため、
            #  実際のエンドポイント名 api_create / api_update で判定する)
            if endpoint in ("accounts.api_create", "accounts.api_update"):
                from flask import flash
                flash("この権限レベルでは勘定科目を変更できません。", "warning")
                return redirect(url_for("accounts.index"))
            # vouchers: 書き込み系操作 (添付・削除) は Lv2 では禁止。
            # 閲覧 (index, verify GET) は許可。Phase 5 で quota 統合に
            # より StorageUsage を消費・解放する書き込みが入ったため、
            # 顧問が容量計上を勝手に操作できないよう明示的にブロックする。
            if endpoint in ("vouchers.attach", "vouchers.delete"):
                from flask import flash
                flash("この権限レベルでは証憑を変更できません。", "warning")
                return redirect(url_for("dashboard.index"))

    # Context processor for dev flag
    @app.context_processor
    def inject_dev_flag():
        return {"is_dev": app.debug}

    # Context processor for CSP nonce (インライン script タグに付与する)
    @app.context_processor
    def inject_csp_nonce():
        return {"csp_nonce": getattr(g, "csp_nonce", "")}

    # Context processor for CAPTCHA
    @app.context_processor
    def inject_captcha_config():
        return {
            "captcha_provider": app.config.get("CAPTCHA_PROVIDER"),
            "captcha_site_key": app.config.get("CAPTCHA_SITE_KEY"),
            "captcha_api_url": app.config.get("CAPTCHA_API_URL"),
        }

    # Context processor for audit
    @app.context_processor
    def inject_audit_context():
        from flask_login import current_user as cu
        if not cu.is_authenticated:
            return {
                "is_acting_as": False,
                "acting_as_user": None,
                "audit_permission_level": None,
                "audit_allowed_account_codes": None,
            }
        from app.services.audit import (
            is_acting_as_auditor, get_acting_as_user,
            get_permission_level, get_allowed_account_codes,
        )
        return {
            "is_acting_as": is_acting_as_auditor(),
            "acting_as_user": get_acting_as_user() if is_acting_as_auditor() else None,
            "audit_permission_level": get_permission_level(),
            "audit_allowed_account_codes": get_allowed_account_codes(),
        }

    # Template filter for account name masking
    @app.template_filter("mask_account")
    def mask_account_filter(account_name, account_code):
        from flask_login import current_user as cu
        if not cu.is_authenticated:
            return account_name
        from app.services.audit import get_allowed_account_codes, mask_account_name
        allowed = get_allowed_account_codes()
        return mask_account_name(account_name, account_code, allowed)

    # Serve service worker from root scope
    @app.route("/sw.js")
    def service_worker():
        from flask import send_from_directory
        return send_from_directory(app.static_folder, "sw.js",
                                   mimetype="application/javascript")

    # Security headers
    @app.after_request
    def set_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # CSP: script-src から 'unsafe-inline' を排除し、インライン script は
        # nonce、外部 script はホスト allowlist で許可する。インライン
        # イベントハンドラは data-* + 委譲ハンドラ (static/js/app.js) に置換済み。
        #
        # 'unsafe-eval' は Alpine 標準ビルドが Function コンストラクタを使う
        # ため現状必要 (CSP ビルドへの移行は x-data 設定のグローバル参照を
        # 全廃する大規模リファクタが必要なため別タスク)。
        #
        # style-src は既存のインライン style 属性 (119箇所) のため
        # 'unsafe-inline' を許容する (script 実行とは独立)。
        #
        # ただし Service Worker (sw.js) のレスポンスには CSP を付けない。
        # Worker スクリプト応答の CSP は Worker 自身の fetch() に適用される
        # ため、connect-src 'self' が SW 経由の CDN スクリプト取得
        # (fetch(event.request)) を阻害し、Bootstrap / Alpine が読み込まれ
        # なくなる (Firefox で再現。E2E の回帰原因)。
        if request.path != "/sw.js":
            nonce = getattr(g, "csp_nonce", "")
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' 'unsafe-eval' "
                "https://cdn.jsdelivr.net "
                "https://js.hcaptcha.com https://www.google.com "
                "https://www.gstatic.com https://challenges.cloudflare.com; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net "
                "https://fonts.googleapis.com; "
                "font-src 'self' https://cdn.jsdelivr.net "
                "https://fonts.gstatic.com data:; "
                "img-src 'self' data: blob:; "
                "connect-src 'self' https://js.hcaptcha.com "
                "https://www.google.com https://www.gstatic.com "
                "https://challenges.cloudflare.com; "
                "frame-src https://js.hcaptcha.com https://www.google.com "
                "https://challenges.cloudflare.com; "
                "form-action 'self'; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
            )
        response.headers["Permissions-Policy"] = (
            "geolocation=(), microphone=(), camera=()"
        )
        if not app.debug:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        return response

    # CLI commands
    register_cli(app)

    return app


def register_cli(app):
    @app.cli.command("seed")
    def seed_command():
        """標準勘定科目区分を初期投入する"""
        from app.services.seed import seed_account_types
        seed_account_types()
        print("勘定科目区分を投入しました。")

    @app.cli.command("seed-user")
    def seed_user_command():
        """全ユーザーに標準勘定科目を投入する"""
        from app.models.user import User
        from app.services.seed import seed_accounts_for_user
        for user in User.query.all():
            seed_accounts_for_user(user.id)
            print(f"ユーザー {user.username} に標準科目を投入しました。")

    import click

    @app.cli.command("notify-terms-update")
    @click.option("--dry-run", is_flag=True, help="送信せず対象一覧のみ表示")
    @click.option("--limit", type=int, default=None, help="送信件数の上限")
    def notify_terms_update_command(dry_run, limit):
        """規約改訂通知メールを一括送信 (Phase 6 #71)。

        `accepted_terms_version` が `CURRENT_TERMS_VERSION` と一致しない
        メール登録済ユーザー全員にお知らせを送る。運用者が規約改訂
        後にトリガーする想定。
        """
        from flask import url_for
        from sqlalchemy import or_
        from app.models.user import User
        current_version = app.config.get("CURRENT_TERMS_VERSION", "")
        if not current_version:
            print("CURRENT_TERMS_VERSION が未設定のため通知をスキップしました。")
            return

        query = User.query.filter(
            User.email.is_not(None),
            User.email != "",
            or_(
                User.accepted_terms_version != current_version,
                User.accepted_terms_version.is_(None),
            ),
        ).order_by(User.id)
        if limit:
            query = query.limit(limit)
        targets = query.all()

        print(f"対象ユーザー: {len(targets)} 件 (現バージョン: {current_version})")
        if dry_run:
            for u in targets:
                cur = u.accepted_terms_version or "NULL"
                print(f"  [dry-run] {u.id}: {u.username} <{u.email}> (現: {cur})")
            return

        from app.services.mail import send_email
        sent = 0
        failed = 0
        if not app.config.get("SERVER_NAME"):
            print("[warn] SERVER_NAME 未設定: メール本文の URL が "
                  "http://localhost/... になります。")
        with app.test_request_context():
            terms_url = url_for("legal.show", slug="terms", _external=True)
            privacy_url = url_for("legal.show", slug="privacy", _external=True)
            for u in targets:
                try:
                    send_email(
                        u.email,
                        "terms_update",
                        {
                            "username": u.username,
                            "new_version": current_version,
                            "terms_url": terms_url,
                            "privacy_url": privacy_url,
                        },
                        raise_on_send_error=True,
                    )
                    sent += 1
                except Exception as e:
                    print(f"  [warn] {u.id} <{u.email}>: {e}")
                    failed += 1
        print(f"送信完了: 成功 {sent} 件 / 失敗 {failed} 件")

    @app.cli.command("generate-thumbnails")
    @click.option("--dry-run", is_flag=True, help="サムネイル生成をスキップして対象件数のみ表示")
    def generate_thumbnails_command(dry_run):
        """既存画像のサムネイルを一括生成する"""
        from app.models.voucher import Voucher
        from app.models.ai_draft import AIDraft
        from app.services.storage import (
            get_storage_backend, make_thumbnail_key, generate_thumbnail,
        )

        backend = get_storage_backend()
        generated = 0
        skipped = 0
        errors = 0

        for v in Voucher.query.all():
            thumb_key = make_thumbnail_key(v.image_key)
            if backend.exists(thumb_key):
                skipped += 1
                continue
            if dry_run:
                generated += 1
                continue
            try:
                image_data = backend.get(v.image_key)
                thumb_bytes = generate_thumbnail(image_data)
                backend.put(thumb_key, thumb_bytes, "image/jpeg")
                generated += 1
            except Exception as e:
                errors += 1
                print(f"  ERROR: Voucher {v.id}: {e}")

        for d in AIDraft.query.filter(AIDraft.status.in_(["analyzed"])).all():
            thumb_key = make_thumbnail_key(d.image_key)
            if backend.exists(thumb_key):
                skipped += 1
                continue
            if dry_run:
                generated += 1
                continue
            try:
                image_data = backend.get(d.image_key)
                thumb_bytes = generate_thumbnail(image_data)
                backend.put(thumb_key, thumb_bytes, "image/jpeg")
                generated += 1
            except Exception as e:
                errors += 1
                print(f"  ERROR: Draft {d.id}: {e}")

        prefix = "[DRY RUN] " if dry_run else ""
        print(f"{prefix}サムネイル生成: {generated}件, スキップ: {skipped}件, エラー: {errors}件")

    @app.cli.command("invite-create")
    @click.argument("email")
    @click.option(
        "--user-type", default="personal",
        type=click.Choice(["personal", "auditor"]),
        help="招待先のアカウント種別",
    )
    @click.option(
        "--expires-in-days", default=7, type=int,
        help="招待トークンの有効期限 (日数)",
    )
    @click.option(
        "--no-email", is_flag=True,
        help="メール送信せずトークンを標準出力のみに表示",
    )
    def invite_create_command(email, user_type, expires_in_days, no_email):
        """招待トークンを発行してメール送信する (Phase 8 #72)。

        トークンの raw 値は SHA-256 ハッシュで保存されるため、メール送信時
        または `--no-email` で標準出力に出力したタイミングが raw を取得
        できる唯一の機会。
        """
        from app.models.invitation import InvitationToken
        from app.services.mail import send_email
        from flask import url_for

        raw, record = InvitationToken.generate(
            email, user_type=user_type,
            expires_in_days=expires_in_days,
        )
        db.session.add(record)
        db.session.commit()

        # register_url の組立て: REGISTRATION_INVITE_ONLY モードでは
        # user_type に応じて register / register_auditor を出し分け
        endpoint = "auth.register_auditor" if user_type == "auditor" else "auth.register"
        from werkzeug.routing import BuildError
        try:
            register_url = url_for(endpoint, token=raw, _external=True)
        except (RuntimeError, BuildError):
            # SERVER_NAME 未設定 (RuntimeError) や endpoint 未登録
            # (BuildError) のときのフォールバック。config の SERVER_NAME /
            # PREFERRED_URL_SCHEME を使って絶対 URL を組み立てる
            # (相対パスだとメール本文として無効)。
            from flask import current_app
            base = current_app.config.get("SERVER_NAME") or "localhost"
            scheme = current_app.config.get("PREFERRED_URL_SCHEME", "https")
            path = "/register/auditor" if user_type == "auditor" else "/register"
            register_url = f"{scheme}://{base}{path}?token={raw}"
            print(
                "[warn] SERVER_NAME が未設定のため URL が不完全な可能性があります。"
                " 環境変数で SERVER_NAME=your.host を設定してください。"
            )

        if not no_email:
            try:
                send_email(email, "invitation", {
                    "email": email,
                    "register_url": register_url,
                    "expires_at": record.expires_at.strftime(
                        "%Y-%m-%d %H:%M UTC"
                    ),
                    "service_label": (
                        "顧問用アカウント" if user_type == "auditor"
                        else "個人アカウント"
                    ),
                })
                print(f"招待メールを送信しました: {email} ({user_type})")
            except Exception as e:
                print(f"メール送信失敗: {e}")
                print("以下の URL を手動で送信してください:")
                print(f"  {register_url}")
        else:
            print(f"招待トークン発行: {email} ({user_type})")
            print(f"  Register URL: {register_url}")
            print(
                f"  Expires at: "
                f"{record.expires_at.isoformat()}"
            )

    @app.cli.command("storage-audit")
    @click.option(
        "--fix", is_flag=True,
        help="StorageUsage の drift を実測値で上書き修正する",
    )
    def storage_audit_command(fix):
        """ストレージ整合性監査 (Phase 5 #70)。

        ``file_size`` NULL の Voucher / AIDraft をストレージから実測して
        埋め、``StorageUsage`` の集計値と実測合計の drift を検出する。
        ``--fix`` で drift を実測値に同期する。
        """
        from app.services.storage_audit import (
            audit_storage_usage, backfill_file_sizes,
        )

        print("=== file_size backfill ===")
        bf = backfill_file_sizes()
        print(
            f"Voucher backfilled: {bf['voucher_backfilled']}, "
            f"AIDraft backfilled: {bf['draft_backfilled']}, "
            f"Errors: {len(bf['errors'])}"
        )
        for e in bf["errors"][:10]:
            print(f"  ERROR: {e}")

        print()
        print("=== StorageUsage drift audit ===")
        au = audit_storage_usage(fix=fix)
        prefix = "[FIX] " if fix else "[DRY] "
        print(
            f"{prefix}Users checked: {au['users_checked']}, "
            f"Drift detected: {au['drift_detected']}, "
            f"Drift fixed: {au['drift_fixed']}"
        )
        for d in au["drifts"][:10]:
            print(
                f"  user={d['user_id']}: measured={d['measured']} "
                f"recorded={d['recorded']} delta={d['delta']:+d}"
            )
