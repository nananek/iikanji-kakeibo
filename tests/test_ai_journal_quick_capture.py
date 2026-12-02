"""トップの「写真を撮って仕訳する」クイック撮影のテスト"""

import io
import re
from unittest.mock import patch

from app.models.ai_config import UserAIConfig
from app.models.ai_draft import AIDraft
from app.models.audit import AuditGrant


def _png_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _ai_config(db, user_id) -> UserAIConfig:
    from app.services.ai_receipt import encrypt_api_key
    cfg = UserAIConfig(
        user_id=user_id, provider="openai",
        api_key_encrypted=encrypt_api_key("k"), model_name="gpt-4",
    )
    db.session.add(cfg)
    db.session.commit()
    return cfg


def _suggestion():
    from app.services.ai_receipt import JournalSuggestion
    return JournalSuggestion(
        title="領収書", description="セブン", date="2026-02-15",
        entry_description="ファミマ",
        lines=[
            {"account_code": "5010", "debit_amount": 100,
             "credit_amount": 0, "description": ""},
            {"account_code": "1010", "debit_amount": 0,
             "credit_amount": 100, "description": ""},
        ],
    )


def _flashes(client):
    with client.session_transaction() as sess:
        return sess.get("_flashes", [])


def _post_image(client, *, mime="image/png", data=None, xhr=False):
    return client.post(
        "/ai-journal/quick",
        data=data if data is not None else {
            "image_file": (io.BytesIO(_png_bytes()), "x.png", mime),
        },
        content_type="multipart/form-data",
        headers={"X-Requested-With": "XMLHttpRequest"} if xhr else None,
    )


def _add_draft(db, user_id, *, status="analyzed"):
    draft = AIDraft(
        user_id=user_id,
        image_key="",
        image_mime="image/png",
        file_hash="0" * 64,
        suggestions_json="[]",
        status=status,
    )
    db.session.add(draft)
    db.session.commit()
    return draft


class TestDashboardCaptureEntry:
    def test_dashboard_shows_capture_at_top(self, db, logged_in_client, user):
        resp = logged_in_client.get("/")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "写真を撮って仕訳する" in html
        assert "フォトライブラリから選ぶ" in html
        assert "画像を選択して仕訳する" in html
        assert "送信完了。" in html
        assert 'capture="environment"' in html
        assert "quick-capture-touch" in html
        assert "quick-capture-desktop" in html

        camera_input = re.search(
            r'<input[^>]*id="quickCameraInput"[^>]*>', html
        ).group(0)
        library_input = re.search(
            r'<input[^>]*id="quickLibraryInput"[^>]*>', html
        ).group(0)
        assert 'capture="environment"' in camera_input
        assert "capture" not in library_input

        # ダッシュボード見出しより前に置かれている
        assert html.index("写真を撮って仕訳する") < html.index(
            '<h2 class="mb-4"><i class="bi bi-speedometer2"></i> ダッシュボード</h2>'
        )

    def test_hidden_for_lv2_auditor(self, db, logged_in_client, user, auditor):
        grant = AuditGrant(
            owner_user_id=user.id,
            auditor_user_id=auditor.id,
            permission_level=2,
            status="active",
        )
        db.session.add(grant)
        db.session.commit()
        _add_draft(db, user.id)
        with logged_in_client.session_transaction() as sess:
            sess["_user_id"] = str(auditor.id)
            sess["acting_as_user_id"] = user.id
            sess["acting_as_permission_level"] = 2

        resp = logged_in_client.get("/")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "写真を撮って仕訳する" not in html
        assert "未処理のAI仕訳下書き" not in html


class TestDashboardDraftNotice:
    def test_shows_pending_draft_count(self, db, logged_in_client, user):
        _add_draft(db, user.id, status="analyzed")
        _add_draft(db, user.id, status="analyzed")
        _add_draft(db, user.id, status="temp")

        resp = logged_in_client.get("/")
        html = resp.data.decode()
        assert "未処理のAI仕訳下書きが 2 件あります" in html
        assert 'href="/ai-journal/drafts"' in html

    def test_no_notice_without_pending_drafts(self, db, logged_in_client, user):
        _add_draft(db, user.id, status="temp")
        resp = logged_in_client.get("/")
        assert "未処理のAI仕訳下書き" not in resp.data.decode()


class TestQuickCapture:
    def test_success_creates_analyzed_draft_and_notifies(
        self, db, logged_in_client, user,
    ):
        _ai_config(db, user.id)
        with patch("app.services.ai_receipt.analyze_and_suggest") as mock_a, \
             patch("app.views.api.store_image_with_thumbnail"), \
             patch("app.views.api._send_draft_notification") as mock_notify:
            mock_a.return_value = [_suggestion()]
            resp = _post_image(logged_in_client)

        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")
        draft = db.session.query(AIDraft).filter_by(user_id=user.id).one()
        assert draft.status == "analyzed"
        assert draft.suggestions_json
        mock_notify.assert_called_once()
        assert (
            "success",
            "写真を受け付けました。AI仕訳の下書きを作成しました。",
        ) in _flashes(logged_in_client)

    def test_xhr_success_returns_json(self, db, logged_in_client, user):
        _ai_config(db, user.id)
        with patch("app.services.ai_receipt.analyze_and_suggest") as mock_a, \
             patch("app.views.api.store_image_with_thumbnail"), \
             patch("app.views.api._send_draft_notification"):
            mock_a.return_value = [_suggestion()]
            resp = _post_image(logged_in_client, xhr=True)

        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["redirect"] == "/"
        assert body["draft_id"]
        draft = db.session.query(AIDraft).filter_by(user_id=user.id).one()
        assert draft.id == body["draft_id"]
        assert (
            "success",
            "写真を受け付けました。AI仕訳の下書きを作成しました。",
        ) in _flashes(logged_in_client)

    def test_xhr_error_returns_json(self, db, logged_in_client, user):
        resp = _post_image(logged_in_client, xhr=True)
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["ok"] is False
        assert "AI API設定" in body["error"]
        assert db.session.query(AIDraft).count() == 0

    def test_missing_file(self, db, logged_in_client, user):
        resp = logged_in_client.post(
            "/ai-journal/quick", data={}, content_type="multipart/form-data",
        )
        assert resp.status_code == 302
        assert any("画像ファイル" in msg for _, msg in _flashes(logged_in_client))
        assert db.session.query(AIDraft).count() == 0

    def test_no_ai_config(self, db, logged_in_client, user):
        resp = _post_image(logged_in_client)
        assert resp.status_code == 302
        assert any("AI API設定" in msg for _, msg in _flashes(logged_in_client))
        assert db.session.query(AIDraft).count() == 0

    def test_unsupported_mime(self, db, logged_in_client, user):
        _ai_config(db, user.id)
        resp = _post_image(logged_in_client, mime="text/plain")
        assert resp.status_code == 302
        assert any("対応していない" in msg for _, msg in _flashes(logged_in_client))
        assert db.session.query(AIDraft).count() == 0

    def test_analyze_failure(self, db, logged_in_client, user):
        _ai_config(db, user.id)
        with patch("app.services.ai_receipt.analyze_and_suggest") as mock_a:
            mock_a.side_effect = ValueError("AI解析に失敗しました")
            resp = _post_image(logged_in_client)
        assert resp.status_code == 302
        assert any("AI解析に失敗しました" in msg
                   for _, msg in _flashes(logged_in_client))
        assert db.session.query(AIDraft).count() == 0

    def test_lv2_auditor_blocked(self, db, logged_in_client, user, auditor):
        grant = AuditGrant(
            owner_user_id=user.id,
            auditor_user_id=auditor.id,
            permission_level=2,
            status="active",
        )
        db.session.add(grant)
        db.session.commit()
        _ai_config(db, user.id)
        with logged_in_client.session_transaction() as sess:
            sess["_user_id"] = str(auditor.id)
            sess["acting_as_user_id"] = user.id
            sess["acting_as_permission_level"] = 2

        resp = _post_image(logged_in_client)
        assert resp.status_code == 302
        assert any("この権限レベルではこの機能を使用できません。" in msg
                   for _, msg in _flashes(logged_in_client))
        assert db.session.query(AIDraft).count() == 0
