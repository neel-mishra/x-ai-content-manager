"""Contract tests for app/operations_dashboard.py telemetry endpoints."""
from __future__ import annotations

import hashlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from app import repository
from app.main import app
from app.x_oauth import PLAIN_POST_COST_USD, URL_POST_COST_USD

ADMIN_KEY = "test-admin-key-wave3"
CLEAN_BODY = "Separate model errors from label definitions before retraining a model."
EDITED_BODY = "Separate model behavior from label definitions before changing prompts."


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X_ADMIN_KEY", ADMIN_KEY)
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {"X-Admin-Key": ADMIN_KEY}


def _create_draft(*, body: str = CLEAN_BODY, version: int = 1, status: str = "review") -> tuple[uuid.UUID, uuid.UUID]:
    with repository.get_connection() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES (%s, 'Summary', 'new') RETURNING id",
            ("Operations Dashboard Test Idea",),
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (idea_id, "post", body, version, status),
        ).fetchone()["id"]
        conn.commit()
    return idea_id, draft_id


def _cleanup(idea_ids: list[uuid.UUID], draft_ids: list[uuid.UUID]) -> None:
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


def test_operations_page_renders_cost_badge_and_metrics():
    response = TestClient(app).get("/operations")
    assert response.status_code == 200
    html = response.text
    assert 'id="costBadge"' in html
    assert 'id="metricsSummary"' in html
    assert 'id="metricCriticPassed"' in html
    assert 'id="metricApprovedClean"' in html
    assert 'id="metricApprovedEdited"' in html
    assert 'id="metricRejected"' in html
    assert "/api/ops/publish-cost" in html
    assert "/api/ops/metrics" in html


def test_publish_cost_endpoint_uses_estimate_helper(client):
    url_response = client.post(
        "/api/ops/publish-cost",
        json={"text": "Read the write-up: https://example.com/post"},
        headers=_headers(),
    )
    assert url_response.status_code == 200
    url_payload = url_response.json()
    assert url_payload["estimated_cost_usd"] == pytest.approx(URL_POST_COST_USD)
    assert url_payload["has_url"] is True
    assert url_payload["label"] == "$0.20 link surcharge"
    assert url_payload["published"] is False

    plain_response = client.post(
        "/api/ops/publish-cost",
        json={"text": "Deterministic state machines prevent duplicate posts."},
        headers=_headers(),
    )
    assert plain_response.status_code == 200
    plain_payload = plain_response.json()
    assert plain_payload["estimated_cost_usd"] == pytest.approx(PLAIN_POST_COST_USD)
    assert plain_payload["has_url"] is False
    assert plain_payload["label"] == "$0.015 standard"
    assert plain_payload["published"] is False


def test_publish_cost_endpoint_requires_admin(client):
    response = client.post(
        "/api/ops/publish-cost",
        json={"text": "Plain text"},
        headers={"X-Admin-Key": "wrong-key"},
    )
    assert response.status_code == 403


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_metrics_endpoint_summarizes_critic_and_approvals(client):
    baseline = client.get("/api/ops/metrics", headers=_headers())
    assert baseline.status_code == 200
    before = baseline.json()

    idea_ids: list[uuid.UUID] = []
    draft_ids: list[uuid.UUID] = []
    try:
        approval_clean = _create_draft(body=CLEAN_BODY, version=1)
        critic_clean = _create_draft(body=CLEAN_BODY, version=1)
        critic_edited = _create_draft(body=EDITED_BODY, version=2)
        critic_rejected = _create_draft(body=CLEAN_BODY, version=1)
        critic_pending = _create_draft(body=CLEAN_BODY, version=1)
        approval_rejected = _create_draft(body=CLEAN_BODY, version=1)
        for pair in (
            approval_clean,
            critic_clean,
            critic_edited,
            critic_rejected,
            critic_pending,
            approval_rejected,
        ):
            idea_ids.append(pair[0])
            draft_ids.append(pair[1])

        repository.upsert_critic_feedback(critic_clean[1], 1, critic_score=0.91, critic_passed=True)
        repository.record_human_decision(critic_clean[1], 1, "approved")

        repository.upsert_critic_feedback(critic_edited[1], 2, critic_score=0.72, critic_passed=False)
        repository.record_human_decision(critic_edited[1], 2, "edited")

        repository.upsert_critic_feedback(critic_rejected[1], 1, critic_score=0.41, critic_passed=True)
        repository.record_human_decision(critic_rejected[1], 1, "rejected")

        repository.upsert_critic_feedback(critic_pending[1], 1, critic_score=0.88, critic_passed=True)

        repository.record_decision(
            approval_clean[1],
            1,
            hashlib.sha256(CLEAN_BODY.encode("utf-8")).hexdigest(),
            "approved",
        )
        repository.record_decision(
            approval_rejected[1],
            1,
            hashlib.sha256(CLEAN_BODY.encode("utf-8")).hexdigest(),
            "rejected",
        )

        response = client.get("/api/ops/metrics", headers=_headers())
        assert response.status_code == 200
        after = response.json()
        for key in (
            "critic_passed",
            "critic_total",
            "approved_without_edit",
            "approved_after_edit",
            "rejected",
            "total_drafts",
            "published",
        ):
            assert key in after
        assert after["published"] is False

        assert after["critic_passed"] - before["critic_passed"] == 3
        assert after["critic_total"] - before["critic_total"] == 4
        assert after["approved_without_edit"] - before["approved_without_edit"] == 2
        assert after["approved_after_edit"] - before["approved_after_edit"] == 1
        assert after["rejected"] - before["rejected"] == 2
        assert after["total_drafts"] - before["total_drafts"] == 6
    finally:
        _cleanup(idea_ids, draft_ids)
