"""End-to-end API facade tests for app/content_ops.py and app/simple_workflow.py."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import repository
from app.main import app

ADMIN_KEY = "test-admin-key-wave1"


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X_ADMIN_KEY", ADMIN_KEY)
    return TestClient(app)


def _headers():
    return {"X-Admin-Key": ADMIN_KEY}


def test_approval_dashboard_redirect_remains_intact(client: TestClient):
    resp = client.get("/dashboard", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/operations"


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_simple_workflow_save_approve_and_guards(client: TestClient):
    with repository.get_connection() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES ('SW Test', 'Summary', 'new') RETURNING id"
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Initial draft body for studio workflow.', 1, 'draft') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        conn.commit()

    try:
        # Missing draft -> 404.
        r404 = client.post(
            f"/api/workspace/drafts/{uuid.uuid4()}",
            headers=_headers(),
            json={"version": 1, "body": "Hello", "action": "save"},
        )
        assert r404.status_code == 404

        # Save with body change increments version and moves draft -> review.
        r_save = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 1,
                "body": "Edited post body — with em dash.",
                "action": "save",
            },
        )
        assert r_save.status_code == 200
        body = r_save.json()
        assert body["status"] == "review"
        assert body["version"] == 2
        assert body["changed"] is True

        # Style-blocking 409 on approve with em dash.
        r_style = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 2,
                "body": "Edited post body — with em dash.",
                "action": "approve",
                "owner_confirmed": True,
            },
        )
        assert r_style.status_code == 409
        assert "issues" in r_style.json()["detail"]

        # Approve without owner_confirmed -> 422.
        r_unconfirmed = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 2,
                "body": "Clean post body: clear operational trade-off without em dashes.",
                "action": "approve",
                "owner_confirmed": False,
            },
        )
        assert r_unconfirmed.status_code == 422

        # Stale version -> 409.
        r_stale = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 1,
                "body": "Clean post body: clear operational trade-off without em dashes.",
                "action": "save",
            },
        )
        assert r_stale.status_code == 409

        # Save + approve in one step increments version to 3 and approves.
        r_approve = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 2,
                "body": "Clean post body: clear operational trade-off without em dashes.",
                "action": "approve",
                "owner_confirmed": True,
            },
        )
        assert r_approve.status_code == 200
        approved_data = r_approve.json()
        assert approved_data["status"] == "approved"
        assert approved_data["version"] == 3
        assert approved_data["changed"] is True

        # Subsequent decision on already decided draft -> 409.
        r_again = client.post(
            f"/api/workspace/drafts/{draft_id}",
            headers=_headers(),
            json={
                "version": 3,
                "body": "Clean post body: clear operational trade-off without em dashes.",
                "action": "reject",
            },
        )
        assert r_again.status_code == 409
    finally:
        with repository.get_connection() as conn:
            conn.execute("DELETE FROM approvals WHERE draft_id = %s", (draft_id,))
            conn.execute("DELETE FROM drafts WHERE id = %s", (draft_id,))
            conn.execute("DELETE FROM ideas WHERE id = %s", (idea_id,))
            conn.commit()


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_content_ops_batch_and_schedule_lifecycle(client: TestClient):
    with repository.get_connection() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES ('Ops Test', 'Summary', 'new') RETURNING id"
        ).fetchone()["id"]
        draft_ok = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Good post: separates model issues from label definitions.', 1, 'draft') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        draft_bad = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Bad post — uses em dash.', 1, 'review') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        conn.commit()

    try:
        # Batch diagnostics endpoint.
        diag = client.get("/api/ops/batch-diagnostics", headers=_headers())
        assert diag.status_code == 200
        assert diag.json()["schema_ready"] is True

        # All-or-nothing batch: one style-failing draft rejects the entire batch.
        r_fail_batch = client.post(
            "/api/ops/batch-decisions",
            headers=_headers(),
            json={
                "items": [
                    {
                        "draft_id": str(draft_ok),
                        "version": 1,
                        "decision": "approved",
                        "evidence_reviewed": True,
                        "privacy_reviewed": True,
                        "originality_reviewed": True,
                    },
                    {
                        "draft_id": str(draft_bad),
                        "version": 1,
                        "decision": "approved",
                        "evidence_reviewed": True,
                        "privacy_reviewed": True,
                        "originality_reviewed": True,
                    },
                ]
            },
        )
        assert r_fail_batch.status_code == 409
        assert repository.get_draft(draft_ok)["status"] == "draft"

        # Valid batch approves draft_ok and rejects draft_bad.
        r_ok_batch = client.post(
            "/api/ops/batch-decisions",
            headers=_headers(),
            json={
                "items": [
                    {
                        "draft_id": str(draft_ok),
                        "version": 1,
                        "decision": "approved",
                        "evidence_reviewed": True,
                        "privacy_reviewed": True,
                        "originality_reviewed": True,
                    },
                    {
                        "draft_id": str(draft_bad),
                        "version": 1,
                        "decision": "rejected",
                    },
                ]
            },
        )
        assert r_ok_batch.status_code == 200
        assert r_ok_batch.json()["count"] == 2
        assert repository.get_draft(draft_ok)["status"] == "approved"
        assert repository.get_draft(draft_bad)["status"] == "rejected"

        # Stage approved draft -> scheduled, then cancel -> approved.
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r_sched = client.post(
            "/api/ops/schedule",
            headers=_headers(),
            json={"draft_id": str(draft_ok), "scheduled_at": future},
        )
        assert r_sched.status_code == 200
        queue_id = r_sched.json()["queue_id"]
        assert repository.get_draft(draft_ok)["status"] == "scheduled"

        r_list = client.get("/api/ops/schedule", headers=_headers())
        assert r_list.status_code == 200
        assert any(item["id"] == queue_id for item in r_list.json()["scheduled_posts"])

        r_cancel = client.post(
            f"/api/ops/schedule/{queue_id}/cancel",
            headers=_headers(),
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"
        assert repository.get_draft(draft_ok)["status"] == "approved"
    finally:
        with repository.get_connection() as conn:
            conn.execute(
                "DELETE FROM scheduled_posts WHERE approval_id IN "
                "(SELECT id FROM approvals WHERE draft_id IN (%s, %s))",
                (draft_ok, draft_bad),
            )
            conn.execute(
                "DELETE FROM approvals WHERE draft_id IN (%s, %s)",
                (draft_ok, draft_bad),
            )
            conn.execute("DELETE FROM drafts WHERE id IN (%s, %s)", (draft_ok, draft_bad))
            conn.execute("DELETE FROM ideas WHERE id = %s", (idea_id,))
            conn.commit()


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_content_ops_ideas_endpoints(client: TestClient):
    unique = uuid.uuid4().hex[:12]
    source_post_id = f"ops_src_{unique}"
    with repository.get_connection() as conn:
        conn.execute(
            "INSERT INTO source_posts (x_post_id, author_handle, body, source_query, post_url) "
            "VALUES (%s, 'neel_src', 'Source post text', 'q', 'https://x.com/i/status/2')",
            (source_post_id,),
        )
        ei_id = conn.execute(
            "INSERT INTO editorial_ideas (source_post_id, title, core_insight, operator_angle, "
            "evidence_status, approval_status) "
            "VALUES (%s, %s, 'Insight', 'Angle', 'rejected', 'pending') RETURNING id",
            (source_post_id, f"Ops Idea {unique}"),
        ).fetchone()["id"]
        conn.commit()

    try:
        r_list = client.get("/api/ops/ideas", headers=_headers())
        assert r_list.status_code == 200
        assert any(i["id"] == ei_id for i in r_list.json()["ideas"])

        # Rejected evidence cannot be prioritized -> 409.
        r_conflict = client.patch(
            f"/api/ops/ideas/{ei_id}",
            headers=_headers(),
            json={"decision": "approved"},
        )
        assert r_conflict.status_code == 409

        # Verify evidence + approve -> 200.
        r_ok = client.patch(
            f"/api/ops/ideas/{ei_id}",
            headers=_headers(),
            json={
                "decision": "approved",
                "evidence_status": "verified",
                "privacy_review_required": False,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "approved"

        # Missing idea -> 404.
        r_404 = client.patch(
            "/api/ops/ideas/99999999",
            headers=_headers(),
            json={"decision": "rejected"},
        )
        assert r_404.status_code == 404
    finally:
        with repository.get_connection() as conn:
            conn.execute("DELETE FROM editorial_ideas WHERE id = %s", (ei_id,))
            conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (source_post_id,))
            conn.commit()
