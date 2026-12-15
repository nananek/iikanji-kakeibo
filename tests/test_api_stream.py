"""SSE 解析 API と Idempotency-Key のテスト

- POST /api/v1/ai/analyze/stream (アップロードから下書きまで 1 接続)
- POST /api/v1/ai/analyze / POST /api/v1/journals の Idempotency-Key
"""

import io
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.models.ai_config import UserAIConfig
from app.models.ai_draft import AIDraft
from app.models.journal import JournalEntry
from app.services.ai_receipt import JournalSuggestion


def _png_bytes() -> bytes:
    try:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format="PNG")
        return buf.getvalue()
    except ImportError:
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 100


def _setup_ai_config(db, user_id):
    from app.services.ai_receipt import encrypt_api_key
    cfg = UserAIConfig(
        user_id=user_id, provider="openai",
        api_key_encrypted=encrypt_api_key("k"),
        model_name="gpt-4",
    )
    db.session.add(cfg)
    db.session.commit()
    return cfg


def _suggestion():
    return JournalSuggestion(
        title="領収書", description="セブン",
        date="2026-02-15", entry_description="ファミマ",
        lines=[
            {"account_code": "5010", "debit_amount": 100,
             "credit_amount": 0, "description": ""},
            {"account_code": "1010", "debit_amount": 0,
             "credit_amount": 100, "description": ""},
        ],
    )


def _events(body: str):
    """SSE の本文から data JSON のリストを返す (コメント行は無視)。"""
    out = []
    for line in body.splitlines():
        if line.startswith("data:"):
            out.append(json.loads(line[5:].strip()))
    return out


def _upload(client, auth_header, headers=None):
    h = dict(auth_header)
    if headers:
        h.update(headers)
    return client.post(
        "/api/v1/ai/analyze/stream",
        headers=h,
        data={
            "image": (io.BytesIO(_png_bytes()), "x.png", "image/png"),
            "comment": "テスト",
        },
        content_type="multipart/form-data",
    )


class TestAnalyzeStream:
    def test_success_streams_progress_and_done(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)

        def fake_analyze(uid, image, mime, comment="", progress_cb=None, **kw):
            if progress_cb:
                progress_cb("thinking", "解析中")
            return [_suggestion()]

        with patch("app.services.ai_receipt.analyze_and_suggest",
                   side_effect=fake_analyze), \
             patch("app.services.storage.store_image_with_thumbnail"):
            resp = _upload(client, auth_header)
            body = resp.get_data(as_text=True)

        assert resp.status_code == 200
        assert resp.mimetype == "text/event-stream"
        events = _events(body)
        assert events[0] == {"stage": "accepted"}
        assert {"stage": "thinking", "detail": "解析中"} in events
        done = events[-1]
        assert done["stage"] == "done"
        assert done["ok"] is True
        assert "draft_id" in done
        assert done["suggestions"][0]["entry_description"] == "ファミマ"
        draft = db.session.get(AIDraft, done["draft_id"])
        assert draft.status == "analyzed"
        assert draft.comment == "テスト"

    def test_idempotency_key_returns_same_draft_without_reanalyzing(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)
        with patch("app.services.ai_receipt.analyze_and_suggest",
                   return_value=[_suggestion()]) as mock_a, \
             patch("app.services.storage.store_image_with_thumbnail"):
            resp1 = _upload(client, auth_header,
                            headers={"Idempotency-Key": "capture-abc"})
            first = _events(resp1.get_data(as_text=True))[-1]
            resp2 = _upload(client, auth_header,
                            headers={"Idempotency-Key": "capture-abc"})
            second = _events(resp2.get_data(as_text=True))[-1]

        assert first["stage"] == "done"
        assert second["stage"] == "done"
        assert second["draft_id"] == first["draft_id"]
        assert mock_a.call_count == 1
        assert AIDraft.query.filter_by(user_id=user.id).count() == 1

    def test_ai_error_emits_error_event_and_releases_key(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)
        with patch("app.services.ai_receipt.analyze_and_suggest",
                   side_effect=ValueError("AI解析失敗")):
            resp = _upload(client, auth_header,
                           headers={"Idempotency-Key": "capture-err"})
            events = _events(resp.get_data(as_text=True))
        assert events[-1]["stage"] == "error"
        assert events[-1]["status"] == 400
        # 予約した processing 行は消えているので、同じキーで再試行できる
        assert AIDraft.query.filter_by(
            user_id=user.id, client_key="capture-err"
        ).first() is None
        with patch("app.services.ai_receipt.analyze_and_suggest",
                   return_value=[_suggestion()]), \
             patch("app.services.storage.store_image_with_thumbnail"):
            resp2 = _upload(client, auth_header,
                            headers={"Idempotency-Key": "capture-err"})
            done = _events(resp2.get_data(as_text=True))[-1]
        assert done["stage"] == "done"

    def test_waits_for_parallel_processing_and_returns_its_draft(
        self, db, client, user, auth_header, accounts
    ):
        """並行リクエストが processing 中のときは結果を待って同じ下書きを返す。"""
        _setup_ai_config(db, user.id)
        seed = AIDraft(
            user_id=user.id, image_key="drafts/1/x.png", image_mime="image/png",
            file_hash="h", file_size=100, comment="",
            suggestions_json=json.dumps([{
                "title": "t", "description": "", "date": "2026-02-15",
                "entry_description": "先に終わった解析",
                "lines": [
                    {"account_code": "5010", "debit_amount": 100,
                     "credit_amount": 0, "description": ""},
                    {"account_code": "1010", "debit_amount": 0,
                     "credit_amount": 100, "description": ""},
                ],
            }], ensure_ascii=False),
            status="processing", client_key="capture-parallel",
        )
        db.session.add(seed)
        db.session.commit()
        seed_id = seed.id

        from app.views import api as api_module

        def fake_sleep(_seconds):
            # 並行ワーカーが解析を終えたことにする
            d = db.session.get(AIDraft, seed_id)
            d.status = "analyzed"
            db.session.commit()
            db.session.expire_all()

        with patch.object(api_module.time, "sleep", side_effect=fake_sleep), \
             patch("app.services.ai_receipt.analyze_and_suggest") as mock_a:
            resp = _upload(client, auth_header,
                           headers={"Idempotency-Key": "capture-parallel"})
            done = _events(resp.get_data(as_text=True))[-1]

        assert done["stage"] == "done"
        assert done["draft_id"] == seed_id
        assert done["suggestions"][0]["entry_description"] == "先に終わった解析"
        assert mock_a.call_count == 0

    def test_stale_processing_row_is_replaced(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)
        old = AIDraft(
            user_id=user.id, image_key="", image_mime="image/png",
            comment="", status="processing", client_key="capture-stale",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        db.session.add(old)
        db.session.commit()
        with patch("app.services.ai_receipt.analyze_and_suggest",
                   return_value=[_suggestion()]) as mock_a, \
             patch("app.services.storage.store_image_with_thumbnail"):
            resp = _upload(client, auth_header,
                           headers={"Idempotency-Key": "capture-stale"})
            done = _events(resp.get_data(as_text=True))[-1]
        assert done["stage"] == "done"
        assert mock_a.call_count == 1
        assert AIDraft.query.filter_by(
            user_id=user.id, client_key="capture-stale"
        ).count() == 1

    def test_processing_draft_is_hidden_from_detail_and_image(
        self, db, client, user, auth_header, accounts
    ):
        d = AIDraft(
            user_id=user.id, image_key="drafts/1/x.png", image_mime="image/png",
            comment="", status="processing",
        )
        db.session.add(d)
        db.session.commit()
        resp = client.get(f"/api/v1/ai/drafts/{d.id}", headers=auth_header)
        assert resp.status_code == 404
        resp = client.get(f"/api/v1/ai/drafts/{d.id}/image", headers=auth_header)
        assert resp.status_code == 404

    def test_missing_image_and_bad_key_return_json_errors(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)
        resp = client.post(
            "/api/v1/ai/analyze/stream", headers=auth_header,
            data={}, content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        assert "image" in resp.get_json()["error"]

        resp = _upload(client, auth_header,
                       headers={"Idempotency-Key": "bad key!"})
        assert resp.status_code == 400
        assert "Idempotency-Key" in resp.get_json()["error"]

    def test_no_ai_config_rejected_before_stream(
        self, client, user, auth_header, accounts
    ):
        resp = _upload(client, auth_header)
        assert resp.status_code == 400
        assert resp.is_json
        assert "AI API設定" in resp.get_json()["error"]


class TestJournalIdempotency:
    def _payload(self, draft_id=None):
        return {
            "date": "2026-02-15",
            "description": "ファミマ",
            "lines": [
                {"account_code": "5010", "debit": 100, "credit": 0},
                {"account_code": "1010", "debit": 0, "credit": 100},
            ],
            **({"draft_id": draft_id} if draft_id else {}),
        }

    def test_same_key_creates_only_one_entry(
        self, db, client, user, auth_header, accounts
    ):
        headers = {**auth_header, "Idempotency-Key": "draft-77"}
        resp1 = client.post("/api/v1/journals", headers=headers,
                            json=self._payload())
        resp2 = client.post("/api/v1/journals", headers=headers,
                            json=self._payload())
        assert resp1.status_code == 201
        assert resp2.status_code == 201
        assert resp1.get_json()["id"] == resp2.get_json()["id"]
        assert resp2.get_json()["duplicate"] is True
        assert JournalEntry.query.filter_by(user_id=user.id).count() == 1

    def test_draft_retry_with_key_does_not_create_duplicate(
        self, db, client, user, auth_header, accounts
    ):
        d = AIDraft(
            user_id=user.id, image_key="drafts/1/x.png", image_mime="image/png",
            file_hash="a" * 64, file_size=100, status="analyzed",
            suggestions_json="[]",
        )
        db.session.add(d)
        db.session.commit()
        headers = {**auth_header, "Idempotency-Key": f"draft-{d.id}"}
        with patch("app.views.api.create_voucher_from_draft"):
            resp1 = client.post("/api/v1/journals", headers=headers,
                                json=self._payload(d.id))
            # 通信断で応答が失われたあとの再送 (下書きは既に消えている)
            resp2 = client.post("/api/v1/journals", headers=headers,
                                json=self._payload(d.id))
        assert resp1.status_code == 201
        assert resp2.status_code == 201
        assert resp1.get_json()["id"] == resp2.get_json()["id"]
        assert JournalEntry.query.filter_by(user_id=user.id).count() == 1

    def test_draft_retry_without_key_is_rejected_without_new_entry(
        self, db, client, user, auth_header, accounts
    ):
        d = AIDraft(
            user_id=user.id, image_key="drafts/1/x.png", image_mime="image/png",
            file_hash="a" * 64, file_size=100, status="analyzed",
            suggestions_json="[]",
        )
        db.session.add(d)
        db.session.commit()
        resp1 = client.post("/api/v1/journals", headers=auth_header,
                            json=self._payload(d.id))
        resp2 = client.post("/api/v1/journals", headers=auth_header,
                            json=self._payload(d.id))
        assert resp1.status_code == 201
        assert resp2.status_code == 400
        assert JournalEntry.query.filter_by(user_id=user.id).count() == 1

    def test_invalid_key_rejected(
        self, client, auth_header, accounts
    ):
        headers = {**auth_header, "Idempotency-Key": "a" * 130}
        resp = client.post("/api/v1/journals", headers=headers,
                           json=self._payload())
        assert resp.status_code == 400
        assert "Idempotency-Key" in resp.get_json()["error"]

    def test_analyze_one_shot_accepts_idempotency_key(
        self, db, client, user, auth_header, accounts
    ):
        _setup_ai_config(db, user.id)
        headers = {**auth_header, "Idempotency-Key": "capture-once"}
        with patch("app.services.ai_receipt.analyze_and_suggest",
                   return_value=[_suggestion()]) as mock_a, \
             patch("app.services.storage.store_image_with_thumbnail"):
            r1 = client.post(
                "/api/v1/ai/analyze", headers=headers,
                data={"image": (io.BytesIO(_png_bytes()), "x.png", "image/png")},
                content_type="multipart/form-data",
            )
            r2 = client.post(
                "/api/v1/ai/analyze", headers=headers,
                data={"image": (io.BytesIO(_png_bytes()), "x.png", "image/png")},
                content_type="multipart/form-data",
            )
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.get_json()["draft_id"] == r2.get_json()["draft_id"]
        assert mock_a.call_count == 1
