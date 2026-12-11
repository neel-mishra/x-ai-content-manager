"""PostgreSQL data access for Wave 2B X API idempotency, cursors, and usage logs.

Isolated from ``app/repository.py`` so Wave 2 lanes remain conflict-free.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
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
# Discovery cursors (migration 013)
# ---------------------------------------------------------------------------

def get_discovery_cursor(
    source_key: str,
    *,
    conn: psycopg.Connection | None = None,
) -> str | None:
    """Return the persisted ``since_id`` cursor for ``source_key``, or None."""
    if not source_key:
        raise ValueError("source_key must be non-empty")
    with _connection_scope(conn) as active:
        row = active.execute(
            "SELECT since_id FROM discovery_cursors WHERE source_key = %s",
            (source_key,),
        ).fetchone()
    return row["since_id"] if row else None


def set_discovery_cursor(
    source_key: str,
    since_id: str,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Upsert the ``since_id`` cursor for ``source_key``."""
    if not source_key:
        raise ValueError("source_key must be non-empty")
    if not since_id:
        raise ValueError("since_id must be non-empty")
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO discovery_cursors (source_key, since_id, updated_at) "
            "VALUES (%s, %s, now()) "
            "ON CONFLICT (source_key) DO UPDATE SET "
            "since_id = EXCLUDED.since_id, updated_at = now() "
            "RETURNING source_key, since_id, updated_at",
            (source_key, since_id),
        ).fetchone()


# ---------------------------------------------------------------------------
# X API usage logging (migration 013)
# ---------------------------------------------------------------------------

def log_x_api_usage(
    endpoint: str,
    status: int | None,
    cost_usd: float | Decimal = 0.0,
    meta: dict[str, Any] | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Insert one usage record into ``x_api_usage_log``."""
    payload = json.dumps(meta or {}, default=str)
    with transaction(conn) as active:
        return active.execute(
            "INSERT INTO x_api_usage_log (endpoint, status, cost_usd, meta) "
            "VALUES (%s, %s, %s, %s::jsonb) "
            "RETURNING id, endpoint, status, cost_usd, meta, created_at",
            (endpoint, status, Decimal(str(cost_usd)), payload),
        ).fetchone()


# ---------------------------------------------------------------------------
# Publish idempotency & in-flight guard state (migration 013)
# ---------------------------------------------------------------------------

def _conflict_result(
    reason: str,
    *,
    x_post_id: str | None = None,
    publish_idempotency_key: str | None = None,
) -> dict[str, Any]:
    return {
        "claimed": False,
        "reason": reason,
        "x_post_id": x_post_id,
        "publish_idempotency_key": publish_idempotency_key,
    }


def _check_existing_key(
    active: psycopg.Connection,
    publish_idempotency_key: str,
) -> dict[str, Any] | None:
    draft_match = active.execute(
        "SELECT id, status, x_post_id, publish_idempotency_key, publish_in_flight "
        "FROM drafts WHERE publish_idempotency_key = %s FOR UPDATE",
        (publish_idempotency_key,),
    ).fetchone()
    if draft_match:
        if draft_match["x_post_id"]:
            return _conflict_result(
                "x_post_id_exists",
                x_post_id=draft_match["x_post_id"],
                publish_idempotency_key=publish_idempotency_key,
            )
        if draft_match["publish_in_flight"]:
            return _conflict_result(
                "publish_in_flight",
                publish_idempotency_key=publish_idempotency_key,
            )
        return _conflict_result(
            "duplicate_idempotency_key",
            publish_idempotency_key=publish_idempotency_key,
        )

    sched_match = active.execute(
        "SELECT id, status, x_post_id, publish_idempotency_key "
        "FROM scheduled_posts WHERE publish_idempotency_key = %s FOR UPDATE",
        (publish_idempotency_key,),
    ).fetchone()
    if sched_match:
        if sched_match["x_post_id"]:
            return _conflict_result(
                "x_post_id_exists",
                x_post_id=sched_match["x_post_id"],
                publish_idempotency_key=publish_idempotency_key,
            )
        if sched_match["status"] == "processing":
            return _conflict_result(
                "publish_in_flight",
                publish_idempotency_key=publish_idempotency_key,
            )
        return _conflict_result(
            "duplicate_idempotency_key",
            publish_idempotency_key=publish_idempotency_key,
        )
    return None


def claim_publish_slot(
    *,
    publish_idempotency_key: str,
    draft_id: UUID | str | None = None,
    scheduled_post_id: UUID | str | None = None,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Atomically check publish guards and mark the target row as in-flight."""
    if not publish_idempotency_key:
        raise ValueError("publish_idempotency_key must be non-empty")

    with transaction(conn) as active:
        key_conflict = _check_existing_key(active, publish_idempotency_key)
        if key_conflict is not None:
            return key_conflict

        if draft_id is not None:
            draft_row = active.execute(
                "SELECT id, status, x_post_id, publish_idempotency_key, publish_in_flight "
                "FROM drafts WHERE id = %s FOR UPDATE",
                (draft_id,),
            ).fetchone()
            if not draft_row:
                raise LookupError(f"Draft not found: {draft_id}")
            if draft_row["x_post_id"]:
                return _conflict_result(
                    "x_post_id_exists",
                    x_post_id=draft_row["x_post_id"],
                    publish_idempotency_key=draft_row["publish_idempotency_key"],
                )
            if draft_row["publish_in_flight"]:
                return _conflict_result(
                    "publish_in_flight",
                    publish_idempotency_key=draft_row["publish_idempotency_key"],
                )
            if draft_row["status"] == "published":
                return _conflict_result(
                    "already_published",
                    x_post_id=draft_row["x_post_id"],
                    publish_idempotency_key=draft_row["publish_idempotency_key"],
                )

        if scheduled_post_id is not None:
            sched_row = active.execute(
                "SELECT id, status, x_post_id, publish_idempotency_key "
                "FROM scheduled_posts WHERE id = %s FOR UPDATE",
                (scheduled_post_id,),
            ).fetchone()
            if not sched_row:
                raise LookupError(f"Scheduled post not found: {scheduled_post_id}")
            if sched_row["x_post_id"]:
                return _conflict_result(
                    "x_post_id_exists",
                    x_post_id=sched_row["x_post_id"],
                    publish_idempotency_key=sched_row["publish_idempotency_key"],
                )
            if sched_row["status"] == "processing":
                return _conflict_result(
                    "publish_in_flight",
                    publish_idempotency_key=sched_row["publish_idempotency_key"],
                )
            if sched_row["status"] == "published":
                return _conflict_result(
                    "already_published",
                    x_post_id=sched_row["x_post_id"],
                    publish_idempotency_key=sched_row["publish_idempotency_key"],
                )

        if draft_id is not None:
            active.execute(
                "UPDATE drafts SET publish_in_flight = TRUE, "
                "publish_idempotency_key = %s, publish_started_at = now() "
                "WHERE id = %s",
                (publish_idempotency_key, draft_id),
            )
        if scheduled_post_id is not None:
            active.execute(
                "UPDATE scheduled_posts SET status = 'processing', "
                "publish_idempotency_key = %s, publish_started_at = now() "
                "WHERE id = %s",
                (publish_idempotency_key, scheduled_post_id),
            )

    return {
        "claimed": True,
        "reason": None,
        "x_post_id": None,
        "publish_idempotency_key": publish_idempotency_key,
    }


def complete_publish_slot(
    *,
    x_post_id: str,
    publish_idempotency_key: str | None = None,
    draft_id: UUID | str | None = None,
    scheduled_post_id: UUID | str | None = None,
    conn: psycopg.Connection | None = None,
) -> None:
    """Persist ``x_post_id`` and clear in-flight status after a dispatch."""
    if not x_post_id:
        raise ValueError("x_post_id must be non-empty")
    with transaction(conn) as active:
        if draft_id is not None:
            active.execute(
                "UPDATE drafts SET x_post_id = %s, publish_in_flight = FALSE, "
                "published_at = now(), "
                "status = CASE WHEN status IN ('approved', 'scheduled') THEN 'published' ELSE status END "
                "WHERE id = %s",
                (x_post_id, draft_id),
            )
        if scheduled_post_id is not None:
            active.execute(
                "UPDATE scheduled_posts SET x_post_id = %s, status = 'published', "
                "published_at = now(), last_error = NULL "
                "WHERE id = %s",
                (x_post_id, scheduled_post_id),
            )


def release_publish_slot(
    *,
    draft_id: UUID | str | None = None,
    scheduled_post_id: UUID | str | None = None,
    error_message: str | None = None,
    conn: psycopg.Connection | None = None,
) -> None:
    """Release an in-flight publish lock after an error before an x_post_id existed."""
    with transaction(conn) as active:
        if draft_id is not None:
            active.execute(
                "UPDATE drafts SET publish_in_flight = FALSE, "
                "publish_idempotency_key = CASE WHEN x_post_id IS NULL THEN NULL ELSE publish_idempotency_key END "
                "WHERE id = %s",
                (draft_id,),
            )
        if scheduled_post_id is not None:
            active.execute(
                "UPDATE scheduled_posts SET status = 'failed', last_error = %s, "
                "publish_idempotency_key = CASE WHEN x_post_id IS NULL THEN NULL ELSE publish_idempotency_key END "
                "WHERE id = %s AND status = 'processing'",
                (error_message, scheduled_post_id),
            )
