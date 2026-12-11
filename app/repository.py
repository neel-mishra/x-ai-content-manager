"""Pure PostgreSQL data access and atomic draft state primitives.

No FastAPI or HTTP concerns live in this module. All connections opened here
use ``row_factory=dict_row``; legacy callers of ``app.x_oauth._db()`` keep
their default positional-tuple behavior untouched.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row


def get_connection(
    database_url: str | None = None,
    *,
    connect_timeout: int = 5,
) -> psycopg.Connection:
    """Open a psycopg3 connection configured with dict_row."""
    dsn = database_url or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(dsn, connect_timeout=connect_timeout, row_factory=dict_row)


@contextmanager
def _connection_scope(
    conn: psycopg.Connection | None = None,
    *,
    database_url: str | None = None,
) -> Iterator[psycopg.Connection]:
    if conn is not None:
        yield conn
        return
    with get_connection(database_url=database_url) as new_conn:
        yield new_conn


@contextmanager
def transaction(
    conn: psycopg.Connection | None = None,
    *,
    database_url: str | None = None,
) -> Iterator[psycopg.Connection]:
    """Run work inside a database transaction (or savepoint if conn is given)."""
    if conn is not None:
        with conn.transaction():
            yield conn
        return
    with get_connection(database_url=database_url) as new_conn:
        with new_conn.transaction():
            yield new_conn


# ---------------------------------------------------------------------------
# Editorial ideas & schema diagnostics (Wave 1 content_ops support)
# ---------------------------------------------------------------------------

def list_editorial_ideas(
    limit: int = 100,
    *,
    conn: psycopg.Connection | None = None,
) -> list[dict[str, Any]]:
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT i.id, i.title, i.core_insight, i.operator_angle, i.evidence_status, "
            "i.approval_status, i.privacy_review_required, i.created_at, "
            "p.author_handle, p.post_url, g.state, g.draft_id "
            "FROM editorial_ideas i "
            "JOIN source_posts p ON p.x_post_id = i.source_post_id "
            "LEFT JOIN editorial_generations g ON g.editorial_idea_id = i.id "
            "ORDER BY i.created_at DESC, i.id DESC LIMIT %s",
            (limit,),
        ).fetchall()


def get_editorial_idea_for_update(
    idea_id: int,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT id, evidence_status, approval_status, privacy_review_required "
            "FROM editorial_ideas WHERE id = %s FOR UPDATE",
            (idea_id,),
        ).fetchone()


def update_editorial_idea(
    idea_id: int,
    decision: str,
    evidence_status: str | None = None,
    privacy_review_required: bool | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with _connection_scope(conn) as active:
        return active.execute(
            "UPDATE editorial_ideas SET approval_status = %s, "
            "evidence_status = COALESCE(%s, evidence_status), "
            "privacy_review_required = COALESCE(%s, privacy_review_required) "
            "WHERE id = %s "
            "RETURNING id, approval_status, evidence_status, privacy_review_required",
            (decision, evidence_status, privacy_review_required, idea_id),
        ).fetchone()


def get_schema_columns(
    table_names: Sequence[str],
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, set[str]]:
    with _connection_scope(conn) as active:
        rows = active.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = ANY(%s)",
            (list(table_names),),
        ).fetchall()
    present: dict[str, set[str]] = {}
    for row in rows:
        present.setdefault(row["table_name"], set()).add(row["column_name"])
    return present


# ---------------------------------------------------------------------------
# Generation pipeline (Wave 2 call surface)
# ---------------------------------------------------------------------------

def get_idea_for_generation(
    idea_id: int,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    """Fetch and lock an editorial idea + source post for draft generation."""
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT i.id, i.title, i.core_insight, i.operator_angle, "
            "i.approval_status, i.evidence_status, i.privacy_review_required, "
            "p.body AS source_body, p.post_url "
            "FROM editorial_ideas i "
            "JOIN source_posts p ON p.x_post_id = i.source_post_id "
            "WHERE i.id = %s FOR UPDATE OF i",
            (idea_id,),
        ).fetchone()


def reserve_generation_attempt(
    idea_id: int,
    model: str,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    """Reserve a generation slot for an editorial idea, honoring retry limits."""
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO editorial_generations (editorial_idea_id, model) "
            "VALUES (%s, %s) "
            "ON CONFLICT (editorial_idea_id) DO UPDATE SET "
            "state = 'started', failure_category = NULL, finished_at = NULL, "
            "attempt_count = editorial_generations.attempt_count + 1 "
            "WHERE editorial_generations.state = 'failed' "
            "AND ((editorial_generations.failure_category = 'provider_http_400' "
            "AND editorial_generations.attempt_count = 1) "
            "OR (editorial_generations.failure_category = 'invalid_model_output' "
            "AND editorial_generations.attempt_count = 2) "
            "OR (editorial_generations.failure_category = 'invalid_model_output' "
            "AND editorial_generations.attempt_count = 3)) "
            "AND editorial_generations.draft_id IS NULL "
            "RETURNING editorial_idea_id, attempt_count, state",
            (idea_id, model),
        ).fetchone()


def mark_generation_failed(
    idea_id: int,
    category: str,
    *,
    conn: psycopg.Connection | None = None,
) -> bool:
    """Mark an active generation attempt as failed."""
    with transaction(conn) as active:
        row = active.execute(
            "UPDATE editorial_generations SET state = 'failed', failure_category = %s, "
            "finished_at = now() WHERE editorial_idea_id = %s AND state = 'started' "
            "RETURNING editorial_idea_id",
            (category, idea_id),
        ).fetchone()
    return row is not None


def save_generated_draft(
    idea_id: int,
    title: str,
    summary: str,
    source_url: str | None,
    body: str,
    rationale: str,
    factual_checks: Sequence[Any],
    privacy_flags: Sequence[Any],
    *,
    kind: str = "post",
    initial_status: str = "review",
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Persist a generated draft and mark the generation attempt completed."""
    checks_json = json.dumps([str(x)[:240] for x in list(factual_checks)[:5]])
    flags_json = json.dumps([str(x)[:240] for x in list(privacy_flags)[:5]])
    with transaction(conn) as active:
        idea_row = active.execute(
            "INSERT INTO ideas (title, summary, source_url, status) "
            "VALUES (%s, %s, %s, 'new') RETURNING id",
            (title, summary, source_url),
        ).fetchone()
        internal_idea_id = idea_row["id"]
        draft_row = active.execute(
            "INSERT INTO drafts (idea_id, kind, body, status, source_url) "
            "VALUES (%s, %s, %s, %s, %s) "
            "RETURNING id, version, status",
            (internal_idea_id, kind, body, initial_status, source_url),
        ).fetchone()
        active.execute(
            "UPDATE editorial_generations SET state = 'completed', draft_id = %s, "
            "rationale = %s, factual_checks = %s::jsonb, privacy_flags = %s::jsonb, "
            "finished_at = now() WHERE editorial_idea_id = %s",
            (draft_row["id"], rationale, checks_json, flags_json, idea_id),
        )
    return {
        "draft_id": draft_row["id"],
        "idea_id": internal_idea_id,
        "version": draft_row["version"],
        "status": draft_row["status"],
    }


# ---------------------------------------------------------------------------
# Drafts, approvals, transitions, and critic feedback
# ---------------------------------------------------------------------------

def get_draft(
    draft_id: UUID,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT id, idea_id, kind, body, version, status, source_url, created_at "
            "FROM drafts WHERE id = %s",
            (draft_id,),
        ).fetchone()


def get_draft_for_update(
    draft_id: UUID,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    """Lock and return a draft row for update."""
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT id, idea_id, kind, body, version, status, source_url, created_at "
            "FROM drafts WHERE id = %s FOR UPDATE",
            (draft_id,),
        ).fetchone()


def set_draft_body(
    draft_id: UUID,
    body: str,
    new_version: int,
    *,
    status: str = "review",
    expected_version: int | None = None,
    record_revision: bool = False,
    old_body: str | None = None,
    old_version: int | None = None,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    """Update draft body and version atomically, optionally recording revisions."""
    with transaction(conn) as active:
        if record_revision and old_body is not None and old_version is not None:
            active.execute(
                "INSERT INTO draft_revisions (draft_id, version, body) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (draft_id, old_version, old_body),
            )

        if expected_version is not None:
            updated = active.execute(
                "UPDATE drafts SET body = %s, version = %s, status = %s "
                "WHERE id = %s AND version = %s "
                "RETURNING id, idea_id, kind, body, version, status, source_url, created_at",
                (body, new_version, status, draft_id, expected_version),
            ).fetchone()
        else:
            updated = active.execute(
                "UPDATE drafts SET body = %s, version = %s, status = %s "
                "WHERE id = %s "
                "RETURNING id, idea_id, kind, body, version, status, source_url, created_at",
                (body, new_version, status, draft_id),
            ).fetchone()

        if updated and record_revision:
            active.execute(
                "INSERT INTO draft_revisions (draft_id, version, body) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (draft_id, updated["version"], body),
            )
    return updated


def record_decision(
    draft_id: UUID,
    draft_version: int,
    body_sha256: str,
    decision: str,
    *,
    reviewer: str = "owner",
    evidence_reviewed: bool = False,
    privacy_reviewed: bool = False,
    originality_reviewed: bool = False,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Insert an immutable approval/rejection record for a draft version."""
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO approvals "
            "(draft_id, draft_version, body_sha256, decision, reviewer, "
            "evidence_reviewed, privacy_reviewed, originality_reviewed) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id, draft_id, draft_version, body_sha256, decision, reviewer, decided_at",
            (
                draft_id,
                draft_version,
                body_sha256,
                decision,
                reviewer,
                evidence_reviewed,
                privacy_reviewed,
                originality_reviewed,
            ),
        ).fetchone()


def transition_draft(
    draft_id: UUID,
    to_state: str,
    *,
    from_states: Sequence[str] | None = None,
    expected_version: int | None = None,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    """Atomically update drafts.status with optional source-state and version guards."""
    clauses = ["id = %s"]
    params: list[Any] = [to_state, draft_id]
    if from_states is not None:
        clauses.append("status = ANY(%s)")
        params.append(list(from_states))
    if expected_version is not None:
        clauses.append("version = %s")
        params.append(expected_version)

    sql = (
        "UPDATE drafts SET status = %s WHERE "
        + " AND ".join(clauses)
        + " RETURNING id, idea_id, kind, body, version, status, source_url, created_at"
    )
    with transaction(conn) as active:
        return active.execute(sql, tuple(params)).fetchone()


def record_human_decision(
    draft_id: UUID,
    draft_version: int,
    human_decision: str,
    decided_at: datetime | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Upsert human decision telemetry on critic_feedback for a draft version."""
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO critic_feedback (draft_id, draft_version, human_decision, decided_at) "
            "VALUES (%s, %s, %s, COALESCE(%s, now())) "
            "ON CONFLICT (draft_id, draft_version) DO UPDATE SET "
            "human_decision = EXCLUDED.human_decision, "
            "decided_at = EXCLUDED.decided_at "
            "RETURNING draft_id, draft_version, critic_score, critic_passed, "
            "human_decision, decided_at, created_at",
            (draft_id, draft_version, human_decision, decided_at),
        ).fetchone()


def upsert_critic_feedback(
    draft_id: UUID,
    draft_version: int,
    critic_score: float | Decimal | None = None,
    critic_passed: bool | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Store AI voice critic score and pass boolean on critic_feedback."""
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO critic_feedback (draft_id, draft_version, critic_score, critic_passed) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (draft_id, draft_version) DO UPDATE SET "
            "critic_score = EXCLUDED.critic_score, "
            "critic_passed = EXCLUDED.critic_passed "
            "RETURNING draft_id, draft_version, critic_score, critic_passed, "
            "human_decision, decided_at, created_at",
            (draft_id, draft_version, critic_score, critic_passed),
        ).fetchone()


# ---------------------------------------------------------------------------
# Scheduling queue
# ---------------------------------------------------------------------------

def list_scheduled_posts(
    limit: int = 100,
    *,
    conn: psycopg.Connection | None = None,
) -> list[dict[str, Any]]:
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT s.id AS queue_id, s.scheduled_at, s.status AS queue_status, "
            "d.id AS draft_id, d.body, d.version AS current_version, "
            "a.draft_version AS approved_version, a.body_sha256 "
            "FROM scheduled_posts s "
            "JOIN approvals a ON s.approval_id = a.id "
            "JOIN drafts d ON d.id = a.draft_id "
            "ORDER BY s.scheduled_at ASC LIMIT %s",
            (limit,),
        ).fetchall()


def get_approved_draft_for_scheduling(
    draft_id: UUID,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with _connection_scope(conn) as active:
        return active.execute(
            "SELECT d.id AS draft_id, d.kind, d.status, d.version, d.body, "
            "a.id AS approval_id, a.draft_version AS approved_version, a.body_sha256, "
            "a.evidence_reviewed, a.privacy_reviewed, a.originality_reviewed "
            "FROM drafts d "
            "JOIN approvals a ON a.draft_id = d.id AND a.decision = 'approved' "
            "WHERE d.id = %s FOR UPDATE OF d",
            (draft_id,),
        ).fetchone()


def upsert_scheduled_post(
    approval_id: UUID,
    scheduled_at: datetime,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO scheduled_posts (approval_id, scheduled_at, status) "
            "VALUES (%s, %s, 'queued') "
            "ON CONFLICT (approval_id) DO UPDATE SET "
            "scheduled_at = EXCLUDED.scheduled_at, status = 'queued', last_error = NULL "
            "WHERE scheduled_posts.status = 'cancelled' "
            "RETURNING id, approval_id, scheduled_at, status",
            (approval_id, scheduled_at),
        ).fetchone()


def cancel_scheduled_post(
    queue_id: UUID,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any] | None:
    with transaction(conn) as active:
        return active.execute(
            "WITH cancelled AS ("
            "  UPDATE scheduled_posts SET status = 'cancelled' "
            "  WHERE id = %s AND status = 'queued' "
            "  RETURNING id, approval_id"
            ") "
            "SELECT c.id, c.approval_id, a.draft_id "
            "FROM cancelled c JOIN approvals a ON a.id = c.approval_id",
            (queue_id,),
        ).fetchone()
