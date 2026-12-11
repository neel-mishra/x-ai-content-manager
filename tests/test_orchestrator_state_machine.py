"""Unit and DB tests for orchestrator state machine and repository Wave 2 surface."""
from __future__ import annotations

import hashlib
import os
import uuid

import psycopg
import pytest

from app import orchestrator, repository
from app.orchestrator import (
    ALLOWED_TRANSITIONS,
    MISSION_STATE_MAP,
    TERMINAL_STATES,
    VALID_DRAFT_STATES,
    DraftNotFoundError,
    InvalidTransitionError,
    VersionConflictError,
    can_transition,
)
from app.x_oauth import _db


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


def test_state_machine_mapping_and_allowed_transitions():
    assert VALID_DRAFT_STATES == {
        "draft",
        "review",
        "approved",
        "rejected",
        "scheduled",
        "published",
        "failed",
    }
    assert TERMINAL_STATES == {"published", "failed", "rejected"}
    assert MISSION_STATE_MAP["drafting"] == "draft"
    assert MISSION_STATE_MAP["needs_review"] == "review"
    assert "idea" in MISSION_STATE_MAP

    expected_allowed = {
        ("draft", "review"),
        ("review", "approved"),
        ("review", "rejected"),
        ("approved", "scheduled"),
        ("approved", "published"),
        ("scheduled", "published"),
        ("scheduled", "failed"),
        ("scheduled", "approved"),
    }
    for src in VALID_DRAFT_STATES:
        for dst in VALID_DRAFT_STATES:
            assert can_transition(src, dst) is ((src, dst) in expected_allowed)

    for terminal in TERMINAL_STATES:
        assert ALLOWED_TRANSITIONS[terminal] == frozenset()

    assert can_transition("unknown", "review") is False
    assert can_transition("draft", "unknown") is False


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_x_oauth_db_keeps_positional_tuples_and_repository_uses_dicts():
    with _db() as conn:
        row = conn.execute("SELECT 1 AS a, 'ok' AS b").fetchone()
        assert isinstance(row, tuple)
        assert row == (1, "ok")

    with repository.get_connection() as conn:
        row = conn.execute("SELECT 1 AS a, 'ok' AS b").fetchone()
        assert isinstance(row, dict)
        assert row == {"a": 1, "b": "ok"}


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_orchestrator_transitions_and_guards():
    with repository.get_connection() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES ('Test Idea', 'Summary', 'new') RETURNING id"
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Initial body text for testing state transitions.', 1, 'draft') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        conn.commit()

    try:
        # Missing draft raises DraftNotFoundError.
        with pytest.raises(DraftNotFoundError):
            orchestrator.transition_draft(uuid.uuid4(), "review")

        # Unknown target state raises InvalidTransitionError.
        with pytest.raises(InvalidTransitionError):
            orchestrator.transition_draft(draft_id, "nonexistent")

        # Illegal direct transition draft -> approved must raise, not no-op.
        with pytest.raises(InvalidTransitionError):
            orchestrator.transition_draft(draft_id, "approved")
        assert repository.get_draft(draft_id)["status"] == "draft"

        # Version mismatch raises VersionConflictError.
        with pytest.raises(VersionConflictError):
            orchestrator.transition_draft(draft_id, "review", expected_version=99)
        assert repository.get_draft(draft_id)["status"] == "draft"

        # Valid chain: draft -> review -> approved -> scheduled -> approved -> published.
        res = orchestrator.transition_draft(draft_id, "review", expected_version=1)
        assert res["status"] == "review"
        assert res["version"] == 1

        res = orchestrator.transition_draft(draft_id, "approved", expected_version=1)
        assert res["status"] == "approved"

        res = orchestrator.transition_draft(draft_id, "scheduled", expected_version=1)
        assert res["status"] == "scheduled"

        # Cancellation restores approved.
        res = orchestrator.transition_draft(draft_id, "approved", expected_version=1)
        assert res["status"] == "approved"

        res = orchestrator.transition_draft(draft_id, "published", expected_version=1)
        assert res["status"] == "published"

        # Terminal state rejects further transitions.
        with pytest.raises(InvalidTransitionError):
            orchestrator.transition_draft(draft_id, "failed")
        assert repository.get_draft(draft_id)["status"] == "published"
    finally:
        with repository.get_connection() as conn:
            conn.execute("DELETE FROM drafts WHERE id = %s", (draft_id,))
            conn.execute("DELETE FROM ideas WHERE id = %s", (idea_id,))
            conn.commit()


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_repository_wave2_call_surface():
    unique = uuid.uuid4().hex[:12]
    source_post_id = f"src_{unique}"
    with repository.get_connection() as conn:
        conn.execute(
            "INSERT INTO source_posts (x_post_id, author_handle, body, source_query, post_url) "
            "VALUES (%s, 'tester', 'Source body', 'q', 'https://x.com/i/status/1')",
            (source_post_id,),
        )
        ei_id = conn.execute(
            "INSERT INTO editorial_ideas (source_post_id, title, core_insight, operator_angle, "
            "evidence_status, approval_status) "
            "VALUES (%s, %s, 'Core insight', 'Operator angle', 'verified', 'approved') RETURNING id",
            (source_post_id, f"Idea {unique}"),
        ).fetchone()["id"]
        conn.commit()

    created_draft_id = None
    created_internal_idea_id = None
    try:
        with repository.transaction() as conn:
            idea = repository.get_idea_for_generation(ei_id, conn=conn)
            assert idea is not None
            assert idea["title"] == f"Idea {unique}"

        reserved = repository.reserve_generation_attempt(ei_id, "glm-5.3-flash")
        assert reserved is not None
        assert reserved["state"] == "started"

        # Duplicate reservation while started returns None.
        assert repository.reserve_generation_attempt(ei_id, "glm-5.3-flash") is None

        # Mark failed with retryable provider_http_400 and re-reserve.
        assert repository.mark_generation_failed(ei_id, "provider_http_400") is True
        retried = repository.reserve_generation_attempt(ei_id, "glm-5.3-flash")
        assert retried is not None
        assert retried["attempt_count"] == 2

        saved = repository.save_generated_draft(
            ei_id,
            title=f"Idea {unique}",
            summary="Core insight",
            source_url="https://x.com/i/status/1",
            body="Concrete operational mechanism without em dashes.",
            rationale="Clear trade-off.",
            factual_checks=["Check 1"],
            privacy_flags=[],
        )
        created_draft_id = saved["draft_id"]
        created_internal_idea_id = saved["idea_id"]
        assert saved["status"] == "review"
        assert saved["version"] == 1

        # set_draft_body + record_decision + record_human_decision.
        updated = repository.set_draft_body(
            created_draft_id,
            "Updated concrete operational mechanism without em dashes.",
            2,
            expected_version=1,
        )
        assert updated["version"] == 2

        digest = hashlib.sha256(updated["body"].encode("utf-8")).hexdigest()
        approval = repository.record_decision(
            created_draft_id,
            2,
            digest,
            "approved",
            evidence_reviewed=True,
            privacy_reviewed=True,
            originality_reviewed=True,
        )
        assert approval["decision"] == "approved"

        transitioned = repository.transition_draft(
            created_draft_id, "approved", from_states=("review",), expected_version=2
        )
        assert transitioned["status"] == "approved"

        fb = repository.upsert_critic_feedback(created_draft_id, 2, critic_score=0.91, critic_passed=True)
        assert float(fb["critic_score"]) == pytest.approx(0.91)
        assert fb["critic_passed"] is True

        hd = repository.record_human_decision(created_draft_id, 2, "approved")
        assert hd["human_decision"] == "approved"
        assert hd["decided_at"] is not None
    finally:
        with repository.get_connection() as conn:
            if created_draft_id:
                conn.execute("DELETE FROM critic_feedback WHERE draft_id = %s", (created_draft_id,))
                conn.execute("DELETE FROM approvals WHERE draft_id = %s", (created_draft_id,))
                conn.execute("DELETE FROM editorial_generations WHERE editorial_idea_id = %s", (ei_id,))
                conn.execute("DELETE FROM drafts WHERE id = %s", (created_draft_id,))
            else:
                conn.execute("DELETE FROM editorial_generations WHERE editorial_idea_id = %s", (ei_id,))
            if created_internal_idea_id:
                conn.execute("DELETE FROM ideas WHERE id = %s", (created_internal_idea_id,))
            conn.execute("DELETE FROM editorial_ideas WHERE id = %s", (ei_id,))
            conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (source_post_id,))
            conn.commit()
