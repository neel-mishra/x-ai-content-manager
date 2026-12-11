"""Contract tests for app/approval_api.py and app/review.py against PostgreSQL."""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import orchestrator, repository
from app.main import app

ADMIN_KEY = "test-admin-key-wave2c"
CLEAN_BODY = "Before retraining a model, separate model errors from label definitions and business rules."
EDITED_BODY = "Separate model behavior from label definitions before changing prompts or retraining."


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X_ADMIN_KEY", ADMIN_KEY)
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {"X-Admin-Key": ADMIN_KEY}


def _create_draft(
    *,
    body: str = CLEAN_BODY,
    status: str = "review",
    kind: str = "post",
    version: int = 1,
    title: str = "Approval API Test Idea",
) -> tuple[uuid.UUID, uuid.UUID]:
    with repository.get_connection() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES (%s, 'Summary', 'new') RETURNING id",
            (title,),
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (idea_id, kind, body, version, status),
        ).fetchone()["id"]
        conn.commit()
    return idea_id, draft_id


def _cleanup_drafts(idea_ids: list[uuid.UUID], draft_ids: list[uuid.UUID]) -> None:
    with repository.get_connection() as conn:
        if draft_ids:
            conn.execute(
                "DELETE FROM scheduled_posts WHERE approval_id IN "
                "(SELECT id FROM approvals WHERE draft_id = ANY(%s))",
                (draft_ids,),
            )
            conn.execute("DELETE FROM critic_feedback WHERE draft_id = ANY(%s)", (draft_ids,))
            conn.execute("DELETE FROM draft_revisions WHERE draft_id = ANY(%s)", (draft_ids,))
            conn.execute("DELETE FROM approvals WHERE draft_id = ANY(%s)", (draft_ids,))
            conn.execute("DELETE FROM drafts WHERE id = ANY(%s)", (draft_ids,))
        if idea_ids:
            conn.execute("DELETE FROM ideas WHERE id = ANY(%s)", (idea_ids,))
        conn.commit()


def _get_critic_feedback(draft_id: uuid.UUID, draft_version: int) -> dict | None:
    with repository.get_connection() as conn:
        return conn.execute(
            "SELECT draft_id, draft_version, critic_score, critic_passed, human_decision, decided_at "
            "FROM critic_feedback WHERE draft_id = %s AND draft_version = %s",
            (draft_id, draft_version),
        ).fetchone()


def _count_rows(table: str, draft_id: uuid.UUID) -> int:
    with repository.get_connection() as conn:
        if table == "scheduled_posts":
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM scheduled_posts s "
                "JOIN approvals a ON a.id = s.approval_id WHERE a.draft_id = %s",
                (draft_id,),
            ).fetchone()
        elif table == "approvals":
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM approvals WHERE draft_id = %s",
                (draft_id,),
            ).fetchone()
        else:
            raise ValueError(f"Unsupported table: {table}")
    return int(row["cnt"])


def test_admin_auth_guards(monkeypatch):
    monkeypatch.delenv("X_ADMIN_KEY", raising=False)
    tc = TestClient(app)
    assert tc.get("/api/dashboard/drafts").status_code == 503
    assert tc.get("/api/research/review").status_code == 503

    monkeypatch.setenv("X_ADMIN_KEY", ADMIN_KEY)
    assert tc.get("/api/dashboard/drafts").status_code == 403
    assert tc.get("/api/dashboard/drafts", headers={"X-Admin-Key": "wrong"}).status_code == 403
    assert tc.get("/api/research/review", headers={"X-Admin-Key": "wrong"}).status_code == 403
    assert (
        tc.post(
            f"/api/dashboard/drafts/{uuid.uuid4()}/decision",
            headers={"X-Admin-Key": "wrong"},
            json={"version": 1, "decision": "rejected"},
        ).status_code
        == 403
    )


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_valid_plain_approval_records_human_decision_and_preserves_critic_scores(
    client: TestClient,
):
    idea_id, draft_id = _create_draft(body=CLEAN_BODY, status="review", version=1)
    try:
        # Seed prior AI voice critic telemetry to confirm upsert preserves score/pass.
        repository.upsert_critic_feedback(draft_id, 1, critic_score=0.92, critic_passed=True)

        resp = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["draft_id"] == str(draft_id)
        assert payload["version"] == 1
        assert payload["decision"] == "approved"
        assert payload["human_decision"] == "approved"
        assert payload["body_sha256"] == hashlib.sha256(CLEAN_BODY.encode("utf-8")).hexdigest()
        assert payload["published"] is False
        assert payload["scheduled"] is False

        draft = repository.get_draft(draft_id)
        assert draft["status"] == "approved"
        assert draft["version"] == 1
        assert _count_rows("approvals", draft_id) == 1

        fb = _get_critic_feedback(draft_id, 1)
        assert fb is not None
        assert fb["human_decision"] == "approved"
        assert fb["decided_at"] is not None
        assert float(fb["critic_score"]) == pytest.approx(0.92)
        assert fb["critic_passed"] is True

        # Dashboard listing reflects status and recorded human_decision.
        listing = client.get("/api/dashboard/drafts", headers=_headers())
        assert listing.status_code == 200
        listed = next(d for d in listing.json()["drafts"] if d["id"] == str(draft_id))
        assert listed["status"] == "approved"
        assert listed["human_decision"] == "approved"
    finally:
        _cleanup_drafts([idea_id], [draft_id])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_edit_then_approve_records_edited_human_decision(client: TestClient):
    idea_id, draft_id = _create_draft(body=CLEAN_BODY, status="review", version=1)
    try:
        patch_resp = client.patch(
            f"/api/dashboard/drafts/{draft_id}",
            headers=_headers(),
            json={"version": 1, "body": EDITED_BODY},
        )
        assert patch_resp.status_code == 200
        patch_data = patch_resp.json()
        assert patch_data["status"] == "review"
        assert patch_data["version"] == 2
        assert patch_data["published"] is False

        # Draft is still in review; human_decision must not be recorded yet.
        assert _get_critic_feedback(draft_id, 1) is None
        assert _get_critic_feedback(draft_id, 2) is None

        # Revision history recorded both v1 and v2.
        hist = client.get(f"/api/dashboard/drafts/{draft_id}/history", headers=_headers())
        assert hist.status_code == 200
        versions = [r["version"] for r in hist.json()["revisions"]]
        assert versions == [2, 1]

        approve_resp = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 2,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert approve_resp.status_code == 200
        approve_data = approve_resp.json()
        assert approve_data["version"] == 2
        assert approve_data["decision"] == "approved"
        assert approve_data["human_decision"] == "edited"
        assert approve_data["body_sha256"] == hashlib.sha256(EDITED_BODY.encode("utf-8")).hexdigest()

        draft = repository.get_draft(draft_id)
        assert draft["status"] == "approved"
        assert draft["version"] == 2
        assert draft["body"] == EDITED_BODY

        fb = _get_critic_feedback(draft_id, 2)
        assert fb is not None
        assert fb["human_decision"] == "edited"
        assert fb["decided_at"] is not None
    finally:
        _cleanup_drafts([idea_id], [draft_id])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_inline_edit_and_approve_records_edited_human_decision(client: TestClient):
    idea_id, draft_id = _create_draft(body=CLEAN_BODY, status="review", version=1)
    try:
        resp = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "body": EDITED_BODY,
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["version"] == 2
        assert data["decision"] == "approved"
        assert data["human_decision"] == "edited"
        assert data["body_sha256"] == hashlib.sha256(EDITED_BODY.encode("utf-8")).hexdigest()

        draft = repository.get_draft(draft_id)
        assert draft["status"] == "approved"
        assert draft["version"] == 2
        assert draft["body"] == EDITED_BODY

        fb = _get_critic_feedback(draft_id, 2)
        assert fb is not None
        assert fb["human_decision"] == "edited"
        assert fb["decided_at"] is not None
    finally:
        _cleanup_drafts([idea_id], [draft_id])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_reject_records_rejected_human_decision(client: TestClient):
    idea_a, draft_a = _create_draft(body=CLEAN_BODY, status="review", version=1)
    idea_b, draft_b = _create_draft(body=CLEAN_BODY, status="draft", version=1)
    try:
        # Plain reject from review.
        r_a = client.post(
            f"/api/dashboard/drafts/{draft_a}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "rejected"},
        )
        assert r_a.status_code == 200
        assert r_a.json()["decision"] == "rejected"
        assert r_a.json()["human_decision"] == "rejected"
        assert repository.get_draft(draft_a)["status"] == "rejected"

        fb_a = _get_critic_feedback(draft_a, 1)
        assert fb_a is not None
        assert fb_a["human_decision"] == "rejected"
        assert fb_a["decided_at"] is not None

        # Terminal rejected draft refuses repeated decision -> 409.
        r_again = client.post(
            f"/api/dashboard/drafts/{draft_a}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "rejected"},
        )
        assert r_again.status_code == 409

        # Edit then reject still records human_decision='rejected'.
        r_edit = client.patch(
            f"/api/dashboard/drafts/{draft_b}",
            headers=_headers(),
            json={"version": 1, "body": EDITED_BODY},
        )
        assert r_edit.status_code == 200
        assert r_edit.json()["version"] == 2

        r_b = client.post(
            f"/api/dashboard/drafts/{draft_b}/decision",
            headers=_headers(),
            json={"version": 2, "decision": "rejected"},
        )
        assert r_b.status_code == 200
        assert r_b.json()["decision"] == "rejected"
        assert r_b.json()["human_decision"] == "rejected"
        assert repository.get_draft(draft_b)["status"] == "rejected"

        fb_b = _get_critic_feedback(draft_b, 2)
        assert fb_b is not None
        assert fb_b["human_decision"] == "rejected"
        assert fb_b["decided_at"] is not None
    finally:
        _cleanup_drafts([idea_a, idea_b], [draft_a, draft_b])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_duplicate_approval_requeue_and_publish_return_409(client: TestClient):
    idea_id, draft_id = _create_draft(body=CLEAN_BODY, status="review", version=1)
    try:
        # First approval succeeds.
        r_approve = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_approve.status_code == 200
        assert repository.get_draft(draft_id)["status"] == "approved"

        # Repeated POST decision on already-approved draft -> 409.
        r_dup_approve = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_dup_approve.status_code == 409

        r_reject_approved = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "rejected"},
        )
        assert r_reject_approved.status_code == 409

        r_patch_approved = client.patch(
            f"/api/dashboard/drafts/{draft_id}",
            headers=_headers(),
            json={"version": 1, "body": EDITED_BODY},
        )
        assert r_patch_approved.status_code == 409

        # Stage approved draft once -> scheduled; duplicate schedule POST -> 409.
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r_sched = client.post(
            "/api/ops/schedule",
            headers=_headers(),
            json={"draft_id": str(draft_id), "scheduled_at": future},
        )
        assert r_sched.status_code == 200
        assert repository.get_draft(draft_id)["status"] == "scheduled"

        r_dup_sched = client.post(
            "/api/ops/schedule",
            headers=_headers(),
            json={"draft_id": str(draft_id), "scheduled_at": future},
        )
        assert r_dup_sched.status_code == 409

        r_decide_sched = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_decide_sched.status_code == 409

        # Transition draft to published via orchestrator; any repeated POST -> 409.
        published = orchestrator.transition_draft(draft_id, "published", expected_version=1)
        assert published["status"] == "published"

        r_pub_decision = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_pub_decision.status_code == 409

        r_pub_reject = client.post(
            f"/api/dashboard/drafts/{draft_id}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "rejected"},
        )
        assert r_pub_reject.status_code == 409

        r_pub_patch = client.patch(
            f"/api/dashboard/drafts/{draft_id}",
            headers=_headers(),
            json={"version": 1, "body": EDITED_BODY},
        )
        assert r_pub_patch.status_code == 409

        r_pub_requeue = client.post(
            "/api/ops/schedule",
            headers=_headers(),
            json={"draft_id": str(draft_id), "scheduled_at": future},
        )
        assert r_pub_requeue.status_code == 409

        r_pub_batch = client.post(
            "/api/ops/batch-decisions",
            headers=_headers(),
            json={
                "items": [
                    {
                        "draft_id": str(draft_id),
                        "version": 1,
                        "decision": "approved",
                        "evidence_reviewed": True,
                        "privacy_reviewed": True,
                        "originality_reviewed": True,
                    }
                ]
            },
        )
        assert r_pub_batch.status_code == 409

        r_pub_workspace = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 1,
                "body": CLEAN_BODY,
                "action": "approve",
                "owner_confirmed": True,
            },
        )
        assert r_pub_workspace.status_code == 409

        # State, approval count, queue count, and human_decision remain unchanged.
        assert repository.get_draft(draft_id)["status"] == "published"
        assert _count_rows("approvals", draft_id) == 1
        assert _count_rows("scheduled_posts", draft_id) == 1
        fb = _get_critic_feedback(draft_id, 1)
        assert fb is not None
        assert fb["human_decision"] == "approved"
    finally:
        _cleanup_drafts([idea_id], [draft_id])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_preserved_stale_version_style_block_and_validation_guards(client: TestClient):
    idea_1, draft_style = _create_draft(
        body="Broken post — uses an em dash.", status="review", version=1
    )
    idea_2, draft_reply = _create_draft(
        body=CLEAN_BODY, status="review", kind="reply", version=1
    )
    idea_3, draft_clean = _create_draft(body=CLEAN_BODY, status="review", version=1)
    try:
        # Missing draft -> 404.
        r_404 = client.post(
            f"/api/dashboard/drafts/{uuid.uuid4()}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "rejected"},
        )
        assert r_404.status_code == 404

        # Invalid decision -> 422.
        r_bad_decision = client.post(
            f"/api/dashboard/drafts/{draft_clean}/decision",
            headers=_headers(),
            json={"version": 1, "decision": "publish"},
        )
        assert r_bad_decision.status_code == 422

        # Missing attestations -> 422.
        r_attest = client.post(
            f"/api/dashboard/drafts/{draft_clean}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": False,
                "originality_reviewed": True,
            },
        )
        assert r_attest.status_code == 422
        assert _get_critic_feedback(draft_clean, 1) is None

        # Style-block 409 preserves structured detail and writes no decision/telemetry.
        r_style = client.post(
            f"/api/dashboard/drafts/{draft_style}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_style.status_code == 409
        detail = r_style.json()["detail"]
        assert detail["error"] == "Writing skill check failed"
        assert any("Em dash" in issue for issue in detail["issues"])
        assert repository.get_draft(draft_style)["status"] == "review"
        assert _count_rows("approvals", draft_style) == 0
        assert _get_critic_feedback(draft_style, 1) is None

        # Inline edit introducing em dash -> 409 and rolls back completely.
        r_inline_style = client.post(
            f"/api/dashboard/drafts/{draft_clean}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "body": "Bad inline edit — contains em dash.",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_inline_style.status_code == 409
        assert repository.get_draft(draft_clean)["version"] == 1
        assert repository.get_draft(draft_clean)["status"] == "review"
        assert _get_critic_feedback(draft_clean, 1) is None

        # Reply kind cannot be approved -> 409.
        r_reply = client.post(
            f"/api/dashboard/drafts/{draft_reply}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_reply.status_code == 409
        assert _get_critic_feedback(draft_reply, 1) is None

        # Stale version after PATCH edit -> 409 on both PATCH and POST decision.
        r_patch = client.patch(
            f"/api/dashboard/drafts/{draft_clean}",
            headers=_headers(),
            json={"version": 1, "body": EDITED_BODY},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["version"] == 2

        r_stale_patch = client.patch(
            f"/api/dashboard/drafts/{draft_clean}",
            headers=_headers(),
            json={"version": 1, "body": "Another body attempt."},
        )
        assert r_stale_patch.status_code == 409

        r_stale_decision = client.post(
            f"/api/dashboard/drafts/{draft_clean}/decision",
            headers=_headers(),
            json={
                "version": 1,
                "decision": "approved",
                "evidence_reviewed": True,
                "privacy_reviewed": True,
                "originality_reviewed": True,
            },
        )
        assert r_stale_decision.status_code == 409
        assert repository.get_draft(draft_clean)["status"] == "review"
        assert _count_rows("approvals", draft_clean) == 0
    finally:
        _cleanup_drafts([idea_1, idea_2, idea_3], [draft_style, draft_reply, draft_clean])


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_research_review_read_only_against_current_schema(client: TestClient):
    post_id = f"review_test_{uuid.uuid4().hex[:12]}"
    post_body = "Institutional memory and evals matter more than prompts in production deployment."
    with repository.get_connection() as conn:
        conn.execute(
            "INSERT INTO source_posts (x_post_id, author_handle, body, source_query, post_url) "
            "VALUES (%s, 'operator_test', %s, 'evals', 'https://x.com/i/status/999')",
            (post_id, post_body),
        )
        conn.commit()

    try:
        resp = client.get("/api/research/review", headers=_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        matched = next((p for p in data["posts"] if p["x_post_id"] == post_id), None)
        assert matched is not None
        assert matched["author_handle"] == "operator_test"
        assert matched["relevance_score"] > 0
        assert "institutional memory" in matched["matched_topics"]
        assert "evals" in matched["matched_topics"]
        assert matched["promotional_signals"] == []
    finally:
        with repository.get_connection() as conn:
            conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (post_id,))
            conn.commit()
